"""Complete installer flows driven with Textual's pilot.

Each flow starts the real application on a copy of the repository files, a
fake host whose profile preflight produced from one of its fixtures, and a
fake bootstrap that replays a recorded event stream. Keys are pressed and
fields filled the way an operator would; the files written are then checked.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import pytest
from installer_testlib import copy_repo, private_key, public_key
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    DataTable,
    Input,
    RadioButton,
    Select,
    SelectionList,
    Static,
    TextArea,
)
from textual.worker import WorkerCancelled
from tui_fakes import (
    DISK_BY_ID,
    FIXTURES,
    FakeHost,
    FakeRunner,
    accepted_on_preflight,
    app,
    context,
    preflight,
)

from pinka_installer import answers as answers_mod
from pinka_installer import apply, cli, hostvars, people, state, vault
from pinka_installer.answers import Researcher
from pinka_installer.paths import Paths
from pinka_installer.tui import capacity, screens_start
from pinka_installer.tui.app import InstallerApp
from pinka_installer.tui.base import Context, StepScreen
from pinka_installer.tui.host import CommandResult, Preflight
from pinka_installer.tui.screens_install import SignalScreen
from pinka_installer.tui.widgets import Confirm, PasswordPrompt, ShownOnce, TypedConfirm

PASSWORD = "correct horse battery staple 42"  # noqa: S105 - test fixture
SIZE = (120, 40)
# Step 5: the capacity plan and its sub-steps.
STEP5 = ("capacity", "capacity_device", "capacity_driver", "capacity_serving")
Flow = Callable[[Pilot[int]], Awaitable[None]]


def drive(installer: InstallerApp, flow: Flow) -> int | None:
    """Run the application with a pilot until the flow is done; returns its result."""

    async def main() -> None:
        async with installer.run_test(size=SIZE) as pilot:
            await settle(pilot)
            await flow(pilot)
            await settle(pilot)

    asyncio.run(main())
    return installer.return_value


async def settle(pilot: Pilot[Any]) -> None:
    """Let workers finish and their results reach the screen.

    Textual cancels a screen's workers when the screen goes, and a worker whose
    answer moves the flow to another screen can still be ending then. So a worker
    of a screen no longer on the stack may end cancelled; any other cancelled
    worker settle waits for fails the test.
    """
    for _ in range(3):
        for worker in list(pilot.app.workers):
            try:
                await worker.wait()
            except WorkerCancelled:
                node = worker.node
                if not isinstance(node, Screen) or node in pilot.app.screen_stack:
                    raise
        await pilot.pause()


def at(pilot: Pilot[Any]) -> str:
    return cast(InstallerApp, pilot.app).current


def shown_errors(pilot: Pilot[Any]) -> list[str]:
    return [
        str(s.content) for s in pilot.app.screen.query(".error").results(Static) if str(s.content)
    ]


async def click(pilot: Pilot[Any], selector: str) -> None:
    """Click a widget; then wait out the button's 0.2 s press effect, which ignores clicks."""
    await pilot.click(selector)
    await pilot.pause(0.25)


async def forward(pilot: Pilot[Any], expect: str) -> None:
    """Press Ctrl+N and expect a screen."""
    await pilot.press("ctrl+n")
    await settle(pilot)
    assert at(pilot) == expect, (at(pilot), shown_errors(pilot))


def fill(pilot: Pilot[Any], **values: str) -> None:
    """Fill inputs by id (underscores become dashes unless the id has them)."""
    screen = pilot.app.screen
    for key, text in values.items():
        found = screen.query(f"#{key}") or screen.query(f"#{key.replace('_', '-')}")
        cast(Input, found.first()).value = text


def pick(pilot: Pilot[Any], button: str) -> None:
    pilot.app.screen.query_one(f"#{button}", RadioButton).value = True


def choose(pilot: Pilot[Any], select: str, value: str) -> None:
    pilot.app.screen.query_one(f"#{select}", Select).value = value


DRIVER_SHOWN = "NVIDIA driver: {} (chosen on the capacity plan)"


def tick(pilot: Pilot[Any], box: str, on: bool = True) -> None:
    pilot.app.screen.query_one(f"#{box}", Checkbox).value = on


def notes(installer: InstallerApp) -> list[str]:
    """Record the notifications (run_test does not show them)."""
    found: list[str] = []

    def record(message: str, **_: Any) -> None:
        found.append(str(message))

    installer.notify = record  # type: ignore[method-assign]
    return found


async def add_researcher(pilot: Pilot[Any], name: str, key: str, admin: bool = False) -> None:
    await click(pilot, "#add")
    await pilot.pause()
    form = pilot.app.screen
    form.query_one("#r-name", Input).value = name
    form.query_one("#r-keys", TextArea).text = key
    form.query_one("#r-admin", Checkbox).value = admin
    await click(pilot, "#r-ok")
    await pilot.pause()


async def welcome_to_mode(pilot: Pilot[Any]) -> None:
    assert at(pilot) == "welcome"
    await forward(pilot, "preflight")
    assert "Outcome:" in str(pilot.app.screen.query_one("#outcome", Static).content)
    await forward(pilot, "mode")


async def secrets_to_progress(pilot: Pilot[Any]) -> None:
    """Secrets, Review, Install: until bootstrap has run."""
    assert at(pilot) == "secrets"
    fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
    await forward(pilot, "review")
    screen = pilot.app.screen
    assert not screen.query(".banner.bad") or all(
        "Fix these first" not in str(s.content) for s in screen.query(".banner.bad").results(Static)
    )
    await forward(pilot, "progress")


async def progress_to_end(pilot: Pilot[Any]) -> None:
    """From a finished install through Doctor and Finish."""
    assert at(pilot) == "progress"
    await forward(pilot, "doctor")
    status = str(pilot.app.screen.query_one("#doctor-status", Static).content)
    assert status == "2 passed · 1 warnings · 0 failures"
    await forward(pilot, "finish")
    await pilot.press("ctrl+n")


def test_fresh_wsl2_with_gpu(repo: Paths, tmp_path: Path) -> None:
    host = FakeHost(preflight("ubuntu2404-wsl2-gpu-kvm"))
    runner = FakeRunner([("events-success.jsonl", 1)])
    installer = app(context(repo, host, runner, machine="pinka-lab"))
    key = public_key()

    async def flow(pilot: Pilot[int]) -> None:
        await welcome_to_mode(pilot)
        await forward(pilot, "machine")
        assert pilot.app.screen.query_one("#power_policy").disabled  # WSL: Windows decides
        await forward(pilot, "capacity")
        screen = pilot.app.screen
        banners = [str(s.content) for s in screen.query(".banner.warn").results(Static)]
        assert any(b.startswith("WSL: the limits come from %UserProfile%") for b in banners)
        assert screen.query_one("#profile", Select).value  # suggested from the GPU
        titles = [str(c.title) for c in screen.query(Collapsible)]
        assert [t.split()[0] for t in titles] == ["RAM", "Disk", "Disk", "VRAM", "VRAM"]
        # The capacity fields an answers file can set, with values other than the defaults.
        fill(pilot, targets="3", ret_prometheus="60d", ret_size="20GB", ret_loki="720h")
        fill(pilot, ret_tempo="168h")
        await forward(pilot, "capacity_device")
        greyed = str(pilot.app.screen.query_one(".greyed", Static).content)
        assert "the Incus pool is a loop file (Capacity plan): no disk to choose" in greyed
        await forward(pilot, "capacity_driver")
        assert "WSL" in str(pilot.app.screen.query_one(".greyed", Static).content)
        await forward(pilot, "capacity_serving")
        await forward(pilot, "researchers")
        await add_researcher(pilot, "researcher2", key)
        await forward(pilot, "remote")
        assert pilot.app.screen.query_one("#ifaces").disabled  # WSL: Windows owns the network
        await forward(pilot, "backups")
        pick(pilot, "type-sftp")
        fill(pilot, sftp_host="backup.example.com", sftp_user="backup", path="/srv/restic/lab")
        await pilot.press("ctrl+n")
        await settle(pilot)
        assert isinstance(pilot.app.screen, ShownOnce)  # the generated restic password
        await click(pilot, "#stored")
        await click(pilot, "#continue")
        await settle(pilot)
        assert at(pilot) == "restore"
        assert pilot.app.screen.query(".greyed")  # not in restore mode
        await forward(pilot, "platform")
        await forward(pilot, "platform_review")
        await forward(pilot, "images")
        await forward(pilot, "secrets")
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        # Edit a step and come back: the review plans the files a second time in this
        # process, as it does whenever an operator changes something there.
        pilot.app.screen.query_one("#edit-secrets", Button).press()
        await settle(pilot)
        assert at(pilot) == "secrets"
        await secrets_to_progress(pilot)
        progress = pilot.app.screen
        assert "ok" in str(progress.query_one("#status", Static).content)
        assert "login.tailscale.com" not in str(progress.query_one("#login", Static).content)
        assert "ssh-ed25519 KEYPLACEHOLDER pinka-deploy@pinka-lab" in str(
            progress.query_one("#deploy-key", Static).content
        )
        await progress_to_end(pilot)

    assert drive(installer, flow) == 1  # doctor warnings
    request = runner.requests[0]
    assert request.machine == "pinka-lab"
    assert request.vault_password == PASSWORD
    assert request.options == []
    values = hostvars.load(repo.host_vars("pinka-lab").read_text(encoding="utf-8"))
    assert values["machine_name"] == "pinka-lab"
    assert values["incus_pool_source"] == "loop"
    assert values["power_policy"] == "os_default"
    assert values["vllm_profile"]
    # The capacity plan's own fields reach host_vars and the answers (and the replay below).
    assert values["incus_concurrent_targets"] == 3
    assert (
        values["observability_prometheus_retention"],
        values["observability_prometheus_retention_size"],
        values["observability_loki_retention"],
        values["observability_tempo_retention"],
    ) == ("60d", "20GB", "720h", "168h")
    saved = answers_mod.load(repo.answers("pinka-lab"), apply.context(repo))
    assert [r.name for r in saved.researchers] == ["researcher1", "researcher2"]
    assert saved.resources.concurrent_targets == 3
    assert saved.telemetry_retention.prometheus_size == "20GB"
    assert saved.backups.repository.host == "backup.example.com"
    assert (
        repo.public_keys("researcher2")
        .read_text(encoding="utf-8")
        .strip()
        .endswith(key.split()[1] + " researcher1@example.com")
    )
    secrets = vault.keys_of(vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD))
    assert "vault_restic_password" in secrets
    assert not repo.state_file.exists()  # finished: no resume state

    # The answers replay (bootstrap.sh --answers, a process of its own) writes
    # byte-identical files; only the vault differs (its encryption is salted, and the
    # replay generates its own secrets).
    replay = copy_repo(tmp_path / "replay")
    shutil.copytree(repo.users_dir, replay.users_dir, dirs_exist_ok=True)
    password_file = tmp_path / "vault-pass"
    password_file.write_text(PASSWORD + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    argv = ["--infra", str(replay.infra), "apply", "--answers", str(repo.answers("pinka-lab"))]
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pinka_installer",
            *argv,
            "--vault-password-file",
            str(password_file),
        ],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    for name in ("host_vars", "answers", "models_lock"):
        mine, theirs = getattr(repo, name), getattr(replay, name)
        if callable(mine):
            mine, theirs = mine("pinka-lab"), theirs("pinka-lab")
        assert theirs.read_bytes() == mine.read_bytes(), name
    keys = {p.name: p.read_bytes() for p in repo.users_dir.glob("*.pub")}
    assert keys == {p.name: p.read_bytes() for p in replay.users_dir.glob("*.pub")}
    assert "researcher2.pub" in keys


def test_bare_metal_with_a_dedicated_pool_disk(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-nvidia-driver-loaded"))
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner))

    async def flow(pilot: Pilot[int]) -> None:
        await welcome_to_mode(pilot)
        await forward(pilot, "machine")
        fill(pilot, name="pinka-lab")
        await forward(pilot, "capacity")
        choose(pilot, "install_driver", "auto")
        pick(pilot, "source-device")
        await forward(pilot, "capacity_device")
        table = pilot.app.screen.query_one("#disks", DataTable)
        table.focus()
        table.move_cursor(row=1)  # the mounted system disk cannot be chosen
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(pilot.app.screen, TypedConfirm)
        table.move_cursor(row=0)
        await pilot.press("enter")
        await pilot.pause()
        dialog = pilot.app.screen
        assert isinstance(dialog, TypedConfirm)
        dialog.query_one("#typed", Input).value = DISK_BY_ID[:-1]
        await pilot.pause()
        assert dialog.query_one("#confirm").disabled  # only the exact path
        dialog.query_one("#typed", Input).value = DISK_BY_ID
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        assert "will be destroyed" in str(pilot.app.screen.query_one("#device", Static).content)
        await forward(pilot, "capacity_driver")
        shown = str(pilot.app.screen.query_one("#driver", Static).content)
        assert shown == DRIVER_SHOWN.format("Install the pinned driver")
        await forward(pilot, "capacity_serving")
        await forward(pilot, "researchers")
        await forward(pilot, "remote")
        fill(pilot, authkey="authkey-placeholder")
        pick(pilot, "login-key")
        await forward(pilot, "backups")
        await forward(pilot, "restore")
        await forward(pilot, "platform")
        await forward(pilot, "platform_review")
        await forward(pilot, "images")
        await forward(pilot, "secrets")
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        banners = [str(s.content) for s in pilot.app.screen.query(".banner.bad").results(Static)]
        assert banners == [f"⚠ {DISK_BY_ID} is formatted as the Incus pool"]
        await forward(pilot, "progress")
        await progress_to_end(pilot)

    assert drive(installer, flow) == 0
    values = hostvars.load(repo.host_vars("pinka-lab").read_text(encoding="utf-8"))
    assert values["incus_pool_source"] == "device"
    assert values["incus_pool_device"] == values["incus_pool_device_confirm"] == DISK_BY_ID
    assert values["incus_pool_device_force_wipe"] is False
    assert values["install_nvidia_driver"] == "auto"
    secrets = vault.keys_of(vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD))
    assert "vault_tailscale_authkey" in secrets


def test_a_disk_with_signatures_needs_wipe(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    installer = app(context(repo, host), first="capacity_device")
    installer.ctx.wizard.answers.storage.source = "device"

    async def flow(pilot: Pilot[int]) -> None:
        table = pilot.app.screen.query_one("#disks", DataTable)
        table.focus()
        table.move_cursor(row=2)
        await pilot.press("enter")
        await pilot.pause()
        pilot.app.screen.query_one("#typed", Input).value = "/dev/disk/by-id/ata-EXAMPLE_HDD_2222"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        wipe = pilot.app.screen
        assert isinstance(wipe, TypedConfirm)
        wipe.query_one("#typed", Input).value = "WIPE"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()

    drive(installer, flow)
    storage = installer.ctx.wizard.answers.storage
    assert storage.force_wipe is True
    assert storage.device == "/dev/disk/by-id/ata-EXAMPLE_HDD_2222"


def test_degraded_host_without_gpu(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner, machine="pinka-lab"))
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await forward(pilot, "preflight")  # every disabled feature needs consent
        assert found[-1] == "tick every disabled feature to continue, or Abort"
        for box in pilot.app.screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity", "capacity_device", "capacity_driver"):
            await forward(pilot, step)
        assert "no GPU detected" in str(pilot.app.screen.query_one(".greyed", Static).content)
        await forward(pilot, "capacity_serving")
        assert "no GPU detected" in str(pilot.app.screen.query_one(".greyed", Static).content)
        for step in ("researchers", "remote", "backups", "restore", "platform"):
            await forward(pilot, step)
        for step in ("platform_review", "images", "secrets"):
            await forward(pilot, step)
        await secrets_to_progress(pilot)

    drive(installer, flow)
    assert runner.requests[0].options == ["--accept-degraded"]
    assert "accept_degraded" in installer.ctx.wizard.consents


SECURE_BOOT = "ubuntu2404-baremetal-nvidia-no-driver-secureboot"


def test_secure_boot_mok_consent(repo: Paths) -> None:
    host = FakeHost(preflight(SECURE_BOOT), fixture=SECURE_BOOT)
    runner = FakeRunner([("events-signal76.jsonl", 76)])
    installer = app(context(repo, host, runner, machine="pinka-lab"))
    found = notes(installer)
    mok = "one-time mok"

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        screen = pilot.app.screen
        assert "Outcome: needs_action" in str(screen.query_one("#outcome", Static).content)
        assert "Machine Owner Key" in "".join(
            str(s.content) for s in screen.query(".banner").results(Static)
        )
        await forward(pilot, "preflight")  # needs_action blocks without the consent
        assert found[-1] == "follow the remediation, then Re-check"
        tick(pilot, "consent-mok")
        await settle(pilot)
        screen = pilot.app.screen
        assert "Outcome: degraded" in str(screen.query_one("#outcome", Static).content)
        assert host.preflight_args[-1] == ["--nvidia-driver", "auto", "--accept-mok-enrollment"]
        assert screen.query_one("#consent-mok", Checkbox).value
        for box in screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity"):
            await forward(pilot, step)
        assert pilot.app.screen.query_one("#install_driver", Select).value == "auto"
        choose(pilot, "install_driver", "manual")
        await pilot.pause()
        await forward(pilot, "capacity")  # refused on the capacity plan, at its field
        assert (
            "✖ Secure Boot without a driver: install the driver yourself first and Re-check "
            "on the Preflight screen, or choose Install the pinned driver or No driver"
        ) in shown_errors(pilot)
        choose(pilot, "install_driver", "auto")
        await pilot.pause()
        for step in ("capacity_device", "capacity_driver"):
            await forward(pilot, step)
        fill(pilot, mok=mok, mok2="typo")
        await forward(pilot, "capacity_driver")
        assert "✖ enter the same one-time password twice" in shown_errors(pilot)
        fill(pilot, mok=mok, mok2=mok)
        for step in ("capacity_serving", "researchers", "remote", "backups", "restore"):
            await forward(pilot, step)
        for step in ("platform", "platform_review", "images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        await forward(pilot, "progress")
        signal = pilot.app.screen
        assert isinstance(signal, SignalScreen)
        assert "MOK Manager" in str(signal.query_one(".banner", Static).content)
        assert "is not enrolled" in str(signal.query_one(".hint", Static).content)
        await click(pilot, "#quit")

    assert drive(installer, flow) == 76
    request = runner.requests[0]
    assert "--accept-mok-enrollment" in request.options
    assert "--mok-password-stdin" in request.options
    assert request.mok_password == mok
    assert installer.ctx.wizard.mok_password == ""  # gone once bootstrap had it
    assert installer.ctx.wizard.answers.gpu.accept_mok_enrollment
    assert mok not in repo.state_file.read_text(encoding="utf-8")
    assert not [c for c in host.calls if c[0][0] == "mokutil"]  # bootstrap imports the key
    exported = repo.answers("pinka-lab").read_text(encoding="utf-8")
    assert "accept_mok_enrollment: true" in exported
    assert mok not in exported


def test_a_lab_node_with_secure_boot_gets_the_mok_password_page(repo: Paths) -> None:
    # A lab node serves no model, but the play installs the driver on it too: with the
    # MOK consent, the driver field and the NVIDIA driver page stay, and the page asks for
    # the one-time password bootstrap needs to import the key.
    host = FakeHost(preflight(SECURE_BOOT), fixture=SECURE_BOOT)
    installer = app(context(repo, host, machine="pinka-lab"))
    mok = "one-time mok"

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        tick(pilot, "consent-mok")
        await settle(pilot)
        for box in pilot.app.screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity"):
            await forward(pilot, step)
        choose(pilot, "node_role", "lab")
        await settle(pilot)
        screen = pilot.app.screen
        assert screen.query_one("#install_driver", Select).value == "auto"
        assert not screen.query("#profile")  # a lab node serves no model
        if screen.query_one("#cap-consent", Checkbox).display:
            tick(pilot, "cap-consent")
            await settle(pilot)
        for step in ("capacity_device", "capacity_driver"):
            await forward(pilot, step)
        screen = pilot.app.screen
        assert DRIVER_SHOWN.format("Install the pinned driver") in str(
            screen.query_one("#driver", Static).content
        )
        await forward(pilot, "capacity_driver")
        assert "✖ enter the same one-time password twice" in shown_errors(pilot)
        fill(pilot, mok=mok, mok2=mok)
        await forward(pilot, "capacity_serving")

    drive(installer, flow)
    wizard = installer.ctx.wizard
    assert wizard.answers.machine.node_role == "lab"
    assert wizard.mok_password == mok
    options = wizard.bootstrap_options()
    assert "--accept-mok-enrollment" in options
    assert "--mok-password-stdin" in options


def test_secure_boot_without_the_driver(repo: Paths) -> None:
    host = FakeHost(preflight(SECURE_BOOT), fixture=SECURE_BOOT)
    installer = app(context(repo, host, machine="pinka-lab"))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await click(pilot, "#skip-driver")
        await settle(pilot)
        screen = pilot.app.screen
        assert "Outcome: degraded" in str(screen.query_one("#outcome", Static).content)
        assert not screen.query("#consent-mok")
        assert host.preflight_args[-1] == ["--nvidia-driver", "skip"]
        for box in screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity"):
            await forward(pilot, step)
        assert pilot.app.screen.query_one("#install_driver", Select).value == "skip"
        for step in ("capacity_device", "capacity_driver"):
            await forward(pilot, step)
        shown = str(pilot.app.screen.query_one("#driver", Static).content)
        assert shown == DRIVER_SHOWN.format("No driver")
        assert not pilot.app.screen.query("#mok")  # no driver: no MOK password
        for step in ("capacity_serving", "researchers", "remote", "backups"):
            await forward(pilot, step)

    drive(installer, flow)
    assert installer.ctx.wizard.answers.gpu.install_driver == "skip"
    assert "accept_mok_enrollment" not in installer.ctx.wizard.consents


def test_secure_boot_choosing_the_driver_after_continuing_without_it(repo: Paths) -> None:
    # "Continue without the driver" on the Preflight screen, then "Install the pinned
    # driver" on the capacity plan: preflight asks for the MOK consent, Next waits, and
    # back on the Preflight screen the consent is offered again (it judges with the
    # capacity plan's choice), so the install gets it and the one-time password.
    host = FakeHost(preflight(SECURE_BOOT), fixture=SECURE_BOOT)
    runner = FakeRunner([("events-signal76.jsonl", 76)])
    installer = app(context(repo, host, runner, machine="pinka-lab"))
    mok = "one-time mok"

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await click(pilot, "#skip-driver")
        await settle(pilot)
        for box in pilot.app.screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity"):
            await forward(pilot, step)
        choose(pilot, "install_driver", "auto")
        await pilot.pause(0.6)
        await settle(pilot)
        await forward(pilot, "capacity")  # Next waits: preflight asks for the consent
        status = str(pilot.app.screen.query_one("#cap-status", Static).content)
        assert status == "Next waits: preflight asks for an action first (see below)"
        for step in ("machine", "mode", "preflight"):
            await pilot.press("ctrl+b")
            await settle(pilot)
            assert installer.current == step
        tick(pilot, "consent-mok")
        await settle(pilot)
        assert host.preflight_args[-1] == ["--nvidia-driver", "auto", "--accept-mok-enrollment"]
        for box in pilot.app.screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity", "capacity_device", "capacity_driver"):
            await forward(pilot, step)
        fill(pilot, mok=mok, mok2=mok)
        for step in ("capacity_serving", "researchers", "remote", "backups", "restore"):
            await forward(pilot, step)
        for step in ("platform", "platform_review", "images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        await forward(pilot, "progress")
        await click(pilot, "#quit")

    assert drive(installer, flow) == 76
    request = runner.requests[0]
    assert "--accept-mok-enrollment" in request.options
    assert request.mok_password == mok
    assert installer.ctx.wizard.answers.gpu.install_driver == "auto"


KEPLER = "ubuntu2404-baremetal-nvidia-kepler-secureboot"


def test_a_gpu_no_driver_is_installed_for(repo: Paths) -> None:
    # No MOK consent and no driver for a GPU the pinned driver's
    # open kernel module does not support, even with "Install the pinned driver".
    host = FakeHost(preflight(KEPLER), fixture=KEPLER)
    installer = app(context(repo, host, machine="pinka-lab"))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        screen = pilot.app.screen
        assert "Outcome: degraded" in str(screen.query_one("#outcome", Static).content)
        assert not screen.query("#consent-mok") and not screen.query("#skip-driver")
        for box in screen.query(".consent-feature").results(Checkbox):
            box.value = True
        await forward(pilot, "mode")
        for step in ("machine", "capacity"):
            await forward(pilot, step)
        choose(pilot, "install_driver", "auto")  # installs nothing for this GPU, asks no MOK
        await pilot.pause()
        for step in ("capacity_device", "capacity_driver"):
            await forward(pilot, step)
        screen = pilot.app.screen
        banner = str(screen.query_one("#gpu-unsupported", Static).content)
        assert "Not usable: the pinned driver does not support this GPU (PCI 10de:1287)" in banner
        assert not screen.query("#mok")
        for step in ("capacity_serving", "researchers", "remote", "backups"):
            await forward(pilot, step)

    drive(installer, flow)
    assert installer.ctx.wizard.answers.gpu.install_driver == "auto"
    assert "accept_mok_enrollment" not in installer.ctx.wizard.consents


def test_unsupported_host_can_only_be_forced_by_typing(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"))
    installer = app(context(repo, host), first="preflight")

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await click(pilot, "#force")
        await pilot.pause()
        dialog = pilot.app.screen
        assert isinstance(dialog, TypedConfirm)
        dialog.query_one("#typed", Input).value = "FORCE UNSUPPORTED"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        await forward(pilot, "mode")

    drive(installer, flow)
    assert installer.ctx.wizard.consents == {"force_unsupported"}
    assert installer.ctx.wizard.bootstrap_options() == ["--force-unsupported"]


def test_forcing_a_host_does_not_skip_an_action(repo: Paths) -> None:
    # Unsupported and an action (the MOK consent): bootstrap refuses it with
    # --force-unsupported too, so the screen does.
    # The fixture's profile with its plan (inference: on): unsupported, with an action;
    # the screen is given it as its preflight result.
    fixture = "ubuntu2404-inference-on-secureboot-no-consent"
    host = FakeHost(preflight(fixture, ["--plan", str(FIXTURES / fixture / "plan.json")]))
    installer = app(context(repo, host))
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        screen = pilot.app.screen
        assert "Outcome: unsupported" in str(screen.query_one("#outcome", Static).content)
        banners = "".join(str(s.content) for s in screen.query(".banner").results(Static))
        assert "Do this first, then Re-check:" in banners
        assert "To install, do this first" not in banners
        assert not screen.query("#kept-lab")
        screen.query_one("#force", Button).press()  # below the MOK banner, out of view
        await pilot.pause()
        await pilot.pause()
        dialog = pilot.app.screen
        assert isinstance(dialog, TypedConfirm)
        dialog.query_one("#typed", Input).value = "FORCE UNSUPPORTED"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        await forward(pilot, "preflight")
        assert found[-1] == (
            "follow the remediation, then Re-check: forcing the host does not skip it"
        )

    drive(installer, flow)
    assert "force_unsupported" in installer.ctx.wizard.consents


KEPT_LAB = "ubuntu2404-kept-lab"


def test_a_kept_lab_alone_goes_on_to_uninstall(repo: Paths) -> None:
    # After an uninstall that did not finish, the lab it kept in the research space
    # is the only action: the screen goes on, and Uninstall finishes it.
    installed(repo)
    host = FakeHost(preflight(KEPT_LAB), installed="pinka-lab", fixture=KEPT_LAB)
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        screen = pilot.app.screen
        assert "Outcome: needs_action" in str(screen.query_one("#outcome", Static).content)
        text = str(screen.query_one("#kept-lab", Static).content)
        assert "This action alone does not hold Next here" in text
        assert "did not finish, choose Uninstall on the next screen" in text
        assert "the capacity plan and the Review screen check the research space" in text
        banners = "".join(str(s.content) for s in screen.query(".banner").results(Static))
        assert "To install, do this first, then Re-check:" in banners
        assert not screen.query("#installed")  # the kept lab's own banner says it
        await forward(pilot, "mode")
        pick(pilot, "mode-uninstall")
        await forward(pilot, "uninstall")
        assert runner.uninstall_calls == [["--dry-run"]]

    drive(installer, flow)


UNINSTALL_OVERRIDES = (
    "--force-unsupported",
    "--accept-degraded",
    "--accept-experimental",
    "--accept-mok-enrollment",
    "--refresh-profile",
)


@pytest.mark.parametrize(
    ("fixture", "args", "outcome", "held"),
    [
        (
            "ubuntu2404-cgroup-v1",
            (),
            "unsupported",
            "this host is unsupported: Abort, or Force",
        ),
        # Unsupported with an action (the MOK consent), which Force would not skip either.
        (
            "ubuntu2404-inference-on-secureboot-no-consent",
            ("--plan", "plan.json"),
            "unsupported",
            "follow the remediation, then Re-check",
        ),
        (SECURE_BOOT, (), "needs_action", "follow the remediation, then Re-check"),
        # Degraded, its lines not ticked; and an experimental tier without the consent.
        (
            "ubuntu2404-baremetal-no-gpu",
            (),
            "degraded",
            "tick every disabled feature to continue, or Abort",
        ),
        ("linuxmint22-baremetal", (), "degraded", "consent to the experimental tier to continue"),
    ],
)
def test_uninstall_is_reached_without_force_or_a_consent(
    repo: Paths, fixture: str, args: tuple[str, ...], outcome: str, held: str
) -> None:
    # Bootstrap's uninstall takes any preflight outcome and excludes every override: on a
    # host with a lab installed, the Preflight screen goes on to Uninstall, nothing is
    # forced or consented, and no override reaches bootstrap.
    installed(repo)
    plan = [a.replace("plan.json", str(FIXTURES / fixture / "plan.json")) for a in args]
    host = FakeHost(preflight(fixture, plan), installed="pinka-lab")
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner))
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        screen = pilot.app.screen
        assert f"Outcome: {outcome}" in str(screen.query_one("#outcome", Static).content)
        text = str(screen.query_one("#installed", Static).content)
        assert "Uninstall runs whatever preflight's outcome here, without Force or a" in text
        assert "no override is recorded for it" in text
        await forward(pilot, "mode")
        banner = str(pilot.app.screen.query_one("#install-held", Static).content)
        assert banner.startswith("Uninstall runs on this host. An install, a restore or a")
        assert held in banner
        # An install, a restore or a modification waits: Next stays here.
        assert pilot.app.screen.query_one("#mode-modify", RadioButton).value
        await forward(pilot, "mode")
        assert found[-1].startswith("choose Uninstall, or go Back to the Preflight screen: ")
        assert held in found[-1]
        pick(pilot, "mode-uninstall")
        await forward(pilot, "uninstall")
        assert runner.uninstall_calls == [["--dry-run"]]
        fill(pilot, confirm="pinka-lab")
        await forward(pilot, "uninstall_run")

    drive(installer, flow)
    wizard = installer.ctx.wizard
    assert not wizard.consents & {"force_unsupported", "accept_degraded", "accept_experimental"}
    assert runner.uninstall_calls[1] == ["--confirm-machine", "pinka-lab"]
    for call in runner.uninstall_calls:
        assert not set(call) & set(UNINSTALL_OVERRIDES)
    assert runner.requests == []  # no install ran


def test_a_forced_host_uninstalls_without_the_override(repo: Paths) -> None:
    # Forcing first changes nothing for an uninstall: the override is for an install.
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"), installed="pinka-lab")
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await click(pilot, "#force")
        await pilot.pause()
        pilot.app.screen.query_one("#typed", Input).value = "FORCE UNSUPPORTED"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        await forward(pilot, "mode")
        assert not pilot.app.screen.query("#install-held")  # forced: nothing holds an install
        pick(pilot, "mode-uninstall")
        await forward(pilot, "uninstall")
        fill(pilot, confirm="pinka-lab")
        await forward(pilot, "uninstall_run")

    drive(installer, flow)
    assert "force_unsupported" in installer.ctx.wizard.consents
    assert runner.uninstall_calls == [["--dry-run"], ["--confirm-machine", "pinka-lab"]]


def test_the_held_reasons_go_once_the_preflight_screen_no_longer_holds(repo: Paths) -> None:
    # Held on the way to Uninstall, then back, forced and on again: nothing holds an
    # install any more, and modify mode goes on.
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"), installed="pinka-lab")
    installer = app(context(repo, host))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await forward(pilot, "mode")
        assert pilot.app.screen.query("#install-held")
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "preflight"
        await click(pilot, "#force")
        await pilot.pause()
        pilot.app.screen.query_one("#typed", Input).value = "FORCE UNSUPPORTED"
        await pilot.pause()
        await click(pilot, "#confirm")
        await pilot.pause()
        await forward(pilot, "mode")
        assert not pilot.app.screen.query("#install-held")
        await forward(pilot, "machine")

    drive(installer, flow)
    assert installer.ctx.wizard.install_held == []


def test_a_resumed_wizard_still_holds_the_install(repo: Paths) -> None:
    # Quit on the Install mode screen while the Preflight screen holds an install: the
    # resumed wizard opens there and still offers only Uninstall.
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"), installed="pinka-lab")
    installer = app(context(repo, host))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        await forward(pilot, "mode")
        await pilot.press("ctrl+q")
        await pilot.pause()
        await click(pilot, "#yes")

    drive(installer, flow)
    saved = state.load(repo.state_file)
    assert saved is not None and saved.screen == "mode"
    assert saved.answers["install_held"] == ["this host is unsupported: Abort, or Force"]
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"), installed="pinka-lab")
    again = app(context(repo, host))
    found = notes(again)

    async def resumed(pilot: Pilot[int]) -> None:
        await forward(pilot, "mode")  # resumes at the saved screen
        banner = str(pilot.app.screen.query_one("#install-held", Static).content)
        assert "this host is unsupported: Abort, or Force" in banner
        await forward(pilot, "mode")
        assert found[-1].startswith("choose Uninstall, or go Back to the Preflight screen: ")
        pick(pilot, "mode-uninstall")
        await forward(pilot, "uninstall")

    drive(again, resumed)


def test_a_resumed_hold_without_a_lab_goes_back_to_the_preflight_screen(repo: Paths) -> None:
    # A wizard resumed after the lab was removed outside the installer: Uninstall is not
    # offered, and the Preflight screen's checks never passed, so the only way on is
    # Back, where the Preflight screen judges the host again (here: still unsupported).
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"))  # nothing installed
    ctx = context(repo, host, machine="pinka-lab")
    ctx.wizard.install_held = ["this host is unsupported: Abort, or Force"]
    installer = app(ctx, first="mode")
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        banner = str(pilot.app.screen.query_one("#install-held", Static).content)
        assert banner.startswith("An install, a restore or a modification waits until")
        assert "Uninstall runs" not in banner
        await forward(pilot, "mode")
        assert found[-1] == (
            "go Back to the Preflight screen: this host is unsupported: Abort, or Force"
        )
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "preflight"
        await forward(pilot, "preflight")
        assert found[-1] == "this host is unsupported: Abort, or Force"

    drive(installer, flow)
    assert installer.ctx.wizard.install_held == []  # no lab: the screen holds it itself


def test_a_supported_host_with_a_lab_holds_nothing(repo: Paths) -> None:
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-nvidia-driver-loaded"), installed="pinka-lab")
    installer = app(context(repo, host))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        assert not pilot.app.screen.query("#installed")
        await forward(pilot, "mode")
        assert not pilot.app.screen.query("#install-held")
        await forward(pilot, "machine")  # modify mode goes on

    drive(installer, flow)


def test_a_preflight_error_does_not_go_on_to_uninstall(repo: Paths) -> None:
    # Bootstrap's uninstall stops on a preflight error (exit 40) too: the screen holds.
    installed(repo)
    profile = preflight("ubuntu2404-cgroup-v1").profile
    host = FakeHost(Preflight(40, profile), installed="pinka-lab")
    installer = app(context(repo, host))
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        assert not pilot.app.screen.query("#installed")
        await forward(pilot, "preflight")
        assert found[-1] == "this host is unsupported: Abort, or Force"

    drive(installer, flow)


def test_an_unsupported_host_without_a_lab_still_needs_force(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-cgroup-v1"))  # nothing installed
    installer = app(context(repo, host))
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        assert not pilot.app.screen.query("#installed")
        await forward(pilot, "preflight")
        assert found[-1] == "this host is unsupported: Abort, or Force"

    drive(installer, flow)
    assert installer.ctx.wizard.install_held == []


def test_only_the_kept_lab_alone_lets_the_preflight_screen_go_on() -> None:
    kept = {"id": "kept_lab", "action": "restore the lab, or purge it"}
    port = {"id": "lab_port_in_use", "action": "free the port"}
    assert screens_start.only_kept_lab({"needs_action": [kept]})
    assert not screens_start.only_kept_lab({"needs_action": [kept, port]})
    assert not screens_start.only_kept_lab({"needs_action": [port]})
    assert not screens_start.only_kept_lab({"needs_action": []})
    assert not screens_start.only_kept_lab({})


def test_the_capacity_plan_waits_while_the_planned_research_space_is_the_kept_lab() -> None:
    # The capacity plan's preflight run (and the Review screen's) gets the plan, whose
    # research space is the Machine screen's (test_plan.py); its waits stop on the kept lab.
    kept = preflight(KEPT_LAB).profile  # the default research space, /srv/pinka
    assert capacity.waits(capacity.Answer(kept), set(), set()) == (
        "preflight asks for an action first"
    )
    other = "ubuntu2404-kept-lab-other-space"
    elsewhere = preflight(other, ["--plan", str(FIXTURES / other / "plan.json")]).profile
    assert capacity.waits(capacity.Answer(elsewhere), set(), set()) == ""


def test_restore_mode(repo: Paths) -> None:
    snapshots = [
        {"time": "2026-01-01T03:00:00Z", "hostname": "pinka-lab", "short_id": "0a1b2c3d",
         "id": "0a1b2c3d" * 8, "paths": ["/srv/pinka", "/var/lib/pinka/backup"]},
    ]  # fmt: skip
    host = FakeHost(
        preflight("ubuntu2404-baremetal-no-gpu"),
        replies={"restic -r": CommandResult(0, json.dumps(snapshots))},
    )
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner, machine="pinka-lab"), first="mode")
    accepted_on_preflight(installer.ctx, host)

    async def flow(pilot: Pilot[int]) -> None:
        pick(pilot, "mode-restore")
        for step in ("machine", *STEP5, "researchers", "remote", "backups"):
            await forward(pilot, step)
        pick(pilot, "type-sftp")
        pick(pilot, "pw-enter")
        fill(
            pilot,
            sftp_host="backup.example.com",
            sftp_user="backup",
            path="/srv/restic/lab",
            pw1="restic-password-for-tests",
            pw2="restic-password-for-tests",
        )
        await forward(pilot, "restore")
        table = pilot.app.screen.query_one("#snapshots", DataTable)
        assert table.row_count == 1
        table.focus()
        await pilot.press("enter")
        await pilot.pause()
        assert pilot.app.screen.query_one("#snapshot", Input).value == "0a1b2c3d"
        for step in ("platform", "platform_review", "images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        banners = [str(s.content) for s in pilot.app.screen.query(".banner.bad").results(Static)]
        assert "⚠ the lab's data is replaced by snapshot 0a1b2c3d" in banners
        await forward(pilot, "progress")

    drive(installer, flow)
    restic = next(c for c in host.calls if c[0][0] == "restic")
    assert restic[0] == ["restic", "-r", "sftp:backup@backup.example.com:/srv/restic/lab",
                         "snapshots", "--json"]  # fmt: skip
    assert restic[1] == {"RESTIC_PASSWORD": "restic-password-for-tests"}
    assert runner.requests[0].options == ["--accept-degraded", "--restore"]
    saved = answers_mod.load(repo.answers("pinka-lab"), apply.context(repo))
    assert (saved.mode, saved.restore_snapshot) == ("restore", "0a1b2c3d")


def installed(repo: Paths) -> None:
    """A lab installed with the CI answers (headless), to modify."""
    loaded = answers_mod.load(repo.infra / "tests" / "answers" / "ci.yml", apply.context(repo))
    loaded.machine.name = "pinka-lab"
    loaded.researchers[0].name = "researcher1"
    plan = apply.plan(
        loaded, repo, vault.Provided(tailscale_authkey="authkey-placeholder"), PASSWORD
    )
    plan.write()


def test_modify_mode_locks_who_is_removed_also_under_another_machine_name(repo: Paths) -> None:
    installed(repo)
    old = repo.host_vars("pinka-old")  # a name the machine had once, with its file
    old.write_text("researchers:\n  - {name: former1}\nresearchers_removed: []\n", encoding="utf-8")
    for machine in ("pinka-lab", "pinka-new", "pinka-old"):
        host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
        ctx = context(repo, host, FakeRunner([]))
        ctx.wizard.answers.machine.name = machine
        installer = app(ctx, first="researchers")

        async def flow(pilot: Pilot[int]) -> None:
            await click(pilot, "#remove")
            await pilot.pause()
            await add_researcher(pilot, "researcher2", public_key(), admin=True)
            await forward(pilot, "remote")

        drive(installer, flow)
        answers = ctx.wizard.answers
        # former1 has no account in the lab installed here, and gets none unseen.
        assert [r.name for r in answers.researchers] == ["researcher2"], machine
        assert answers.researchers_removed == ["researcher1"], machine


@pytest.mark.parametrize("mode", ["fresh", "restore", "modify"])
def test_another_machine_name_shows_the_installed_labs_researchers(repo: Paths, mode: str) -> None:
    installed(repo)
    path = repo.host_vars("pinka-lab")
    text = path.read_text(encoding="utf-8")
    start = text.index("\nresearchers:\n")
    path.write_text(
        f"{text[:start]}\nresearchers:\n  - {{name: researcher1, admin: true}}\n"
        "  - {name: alice2, grafana: no}\nresearchers_removed: [former1, former2]\n",
        encoding="utf-8",
    )
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    ctx = context(repo, host, FakeRunner([]), machine="pinka-new")
    ctx.wizard.answers.mode = mode
    ctx.wizard.answers.researchers = [Researcher("former1")]  # a session from before the lock
    installer = app(ctx, first="researchers")

    async def flow(pilot: Pilot[int]) -> None:
        note = str(pilot.app.screen.query_one("#people-note", Static).content)
        assert "Locked on this host; this list lets them back in: former1." in note
        await forward(pilot, "remote")

    drive(installer, flow)
    found = ctx.wizard.answers.researchers
    assert [(r.name, r.grafana) for r in found] == [
        ("former1", True),
        ("researcher1", True),
        ("alice2", False),
    ]


def test_who_is_removed_is_locked_also_without_a_list_in_the_files(repo: Paths) -> None:
    installed(repo)
    path = repo.host_vars("pinka-lab")
    text = path.read_text(encoding="utf-8")
    path.write_text(text[: text.index("\n# The lab's researchers")] + "\n", encoding="utf-8")
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    ctx = context(repo, host, FakeRunner([]))
    installer = app(ctx, first="researchers")

    async def flow(pilot: Pilot[int]) -> None:
        await click(pilot, "#remove")
        await pilot.pause()
        await add_researcher(pilot, "researcher2", public_key(), admin=True)
        await forward(pilot, "remote")

    drive(installer, flow)
    assert ctx.wizard.answers.researchers_removed == ["researcher1"]


def test_a_list_that_cannot_be_read_is_a_message(repo: Paths) -> None:
    installed(repo)
    bad = repo.host_vars("pinka-old")
    bad.write_text("researchers: [alice2]\n", encoding="utf-8")
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    with pytest.raises(people.PeopleError, match=r"pinka-old\.yml must be a list of"):
        context(repo, host, FakeRunner([]), machine="pinka-old")
    ctx = context(repo, host, FakeRunner([]))
    installer = app(ctx, first="machine")

    async def flow(pilot: Pilot[int]) -> None:
        fill(pilot, name="pinka-old")
        await forward(pilot, "machine")  # it stays, with the reason
        fill(pilot, name="pinka-lab")
        await forward(pilot, STEP5[0])

    drive(installer, flow)
    # A session saved with that name does not go on to the page that reads the list.
    saved = state.State(screen="researchers", answers=ctx.wizard.resume_data())
    saved.answers["answers"]["machine"]["name"] = "pinka-old"
    state.save(saved, repo.state_file)
    resumed = app(context(repo, host, FakeRunner([])))
    found = notes(resumed)

    async def resume(pilot: Pilot[int]) -> None:
        await forward(pilot, "welcome")
        assert "pinka-old.yml must be a list of" in found[-1]

    drive(resumed, resume)


def test_older_answers_lock_nobody_who_was_added_since(repo: Paths) -> None:
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    ctx = context(repo, host, FakeRunner([]))
    path = repo.host_vars("pinka-lab")
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace("\nresearchers:\n", "\nresearchers:\n  - {name: alice2}\n"), encoding="utf-8"
    )
    installer = app(ctx, first="researchers")

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "remote")

    drive(installer, flow)
    assert [r.name for r in ctx.wizard.answers.researchers] == ["researcher1", "alice2"]
    assert ctx.wizard.answers.researchers_removed == []


def test_modify_mode(repo: Paths) -> None:
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    runner = FakeRunner([("events-success.jsonl", 0)])
    ctx = context(repo, host, runner)
    assert ctx.wizard.answers.mode == "modify"  # an installed lab opens in modify mode
    assert ctx.wizard.answers.machine.name == "pinka-lab"
    installer = app(ctx, first="mode")
    accepted_on_preflight(ctx, host)  # the host lacks a GPU: degraded
    host.stored = copy.deepcopy(host.result.profile)  # the last bootstrap's, unchanged
    before = repo.host_vars("pinka-lab").read_text(encoding="utf-8")
    restic = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)

    async def flow(pilot: Pilot[int]) -> None:
        assert pilot.app.screen.query_one("#mode-modify", RadioButton).value
        for step in ("machine", *STEP5, "researchers", "remote", "backups"):
            await forward(pilot, step)
        fill(pilot, schedule="04:30")
        for step in ("restore", "platform", "platform_review", "images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD)  # the existing vault's password
        await forward(pilot, "review")
        titles = [c.title for c in pilot.app.screen.query(Collapsible)]
        assert "ansible/inventory/host_vars/pinka-lab.yml (changed)" in titles
        assert not [t for t in titles if "group_vars/all/main.yml" in t]  # git tracks it
        assert repo.host_vars("pinka-lab").read_text(encoding="utf-8") == before  # not yet
        assert not pilot.app.screen.query_one("#profile-changes", Static).display
        await forward(pilot, "progress")

    drive(installer, flow)
    after = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
    # the existing repository's password is kept: a new one would lock out every backup
    assert after["vault_restic_password"] == restic["vault_restic_password"]
    assert "backup_schedule: '*-*-* 04:30:00'" in repo.host_vars("pinka-lab").read_text(
        encoding="utf-8"
    )
    # The host lacks a GPU: its outcome is degraded, which bootstrap accepts only with
    # the consent, given on the Preflight screen and kept on the capacity plan.
    assert runner.requests[0].options == ["--accept-degraded"]


def test_a_changed_host_profile_is_shown_and_accepted(repo: Paths) -> None:
    # Bootstrap stops (exit 77) when the host profile differs from the stored one in
    # outcome, provider or features without --refresh-profile: the Review screen shows
    # each change, and Install passes it.
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    stored = copy.deepcopy(host.result.profile)
    stored["outcome"] = "supported"
    stored["features"]["gpu_inference"] = True
    host.stored = stored
    runner = FakeRunner([("events-success.jsonl", 0)])
    ctx = context(repo, host, runner)
    installer = app(ctx, first="mode")
    accepted_on_preflight(ctx, host)

    async def flow(pilot: Pilot[int]) -> None:
        for step in ("machine", *STEP5, "researchers", "remote", "backups", "restore"):
            await forward(pilot, step)
        for step in ("platform", "platform_review", "images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD)
        await forward(pilot, "review")
        shown = pilot.app.screen.query_one("#profile-changes", Static)
        assert shown.display
        assert str(shown.content) == (
            "The host profile changes from the one the last bootstrap stored "
            "(/etc/pinka/host-profile.json):\n"
            "- outcome: supported -> degraded\n"
            "- features.gpu_inference: true -> false\n"
            "Install accepts them with bootstrap's --refresh-profile (recorded with its run), "
            "which accepts the host profile bootstrap's own preflight run finds."
        )
        await forward(pilot, "progress")

    drive(installer, flow)
    assert runner.requests[0].options == ["--accept-degraded", "--refresh-profile"]


def test_a_dropdown_value_it_does_not_offer_is_refused_never_a_crash(repo: Paths) -> None:
    # A host_vars file edited by hand or a resumed state can hold a value
    # a dropdown does not offer: the dropdown starts blank, Next names the value (shown
    # as it is, also with markup in it), and nothing shows or keeps another value.
    loaded = preflight("ubuntu2404-baremetal-nvidia-driver-loaded")
    profile = copy.deepcopy(loaded.profile)
    profile["environment"]["confidence"] = "low"  # the provider dropdown is shown
    host = FakeHost(Preflight(loaded.exit_code, profile))
    ctx = context(repo, host, machine="pinka-lab")
    ctx.wizard.profile = profile
    accepted_on_preflight(ctx, host)
    answers = ctx.wizard.answers
    answers.machine.lab_mode = "[B]qa [/]"
    answers.machine.provider = "cloud"
    answers.machine.power_policy = "sleep"
    answers.machine.node_role = "[/]"
    answers.features.inference = ""
    answers.features.training = "gpu"
    answers.gpu.install_driver = "magic"
    answers.gpu.vllm_profile = "nonexistent"
    installer = app(ctx, first="machine")

    async def flow(pilot: Pilot[int]) -> None:
        screen = pilot.app.screen
        for select in ("lab_mode", "provider", "power_policy"):
            assert screen.query_one(f"#{select}", Select).value is Select.NULL
        await forward(pilot, "machine")
        # Drawn as plain text: the markup in the value is shown as typed, never applied.
        assert shown_errors(pilot) == [
            "✖ '[B]qa [/]' is not one of the choices (production, staging): choose one",
            "✖ 'cloud' is not one of the choices (auto, baremetal, vm, wsl2): choose one",
            "✖ 'sleep' is not one of the choices (lab_session_inhibit, never_sleep, "
            "os_default): choose one",
        ]
        assert answers.machine.lab_mode == "[B]qa [/]"  # the value read stays until a choice
        choose(pilot, "lab_mode", "production")
        choose(pilot, "provider", "auto")
        choose(pilot, "power_policy", "never_sleep")
        await forward(pilot, "capacity")
        screen = pilot.app.screen
        for select in ("node_role", "inference", "training", "install_driver", "profile"):
            assert screen.query_one(f"#{select}", Select).value is Select.NULL, select
        await forward(pilot, "capacity")
        # Below the status line: preflight's run refuses the plan of these answers.
        status, *fields = shown_errors(pilot)
        assert status == (
            "Next waits: the plan is refused: node_role must be full, lab or inference (got '[/]')"
        )
        assert fields == [
            "✖ '[/]' is not one of the choices (full, lab, inference): choose one",
            "✖ nothing is chosen: choose auto, on, off",
            "✖ 'gpu' is not one of the choices (auto, cpu, off): choose one",
            "✖ 'magic' is not one of the choices (auto, manual, skip): choose one",
            "✖ vllm_profile 'nonexistent' is not a serving profile (vllm/profiles/: ada-12g)",
        ]
        assert (answers.gpu.install_driver, answers.gpu.vllm_profile) == ("magic", "nonexistent")
        choose(pilot, "node_role", "full")
        await settle(pilot)
        choose(pilot, "inference", "auto")
        choose(pilot, "training", "off")
        choose(pilot, "install_driver", "skip")
        choose(pilot, "profile", "ada-12g")
        await settle(pilot)
        await forward(pilot, "capacity_device")

    drive(installer, flow)
    machine, features, gpu = answers.machine, answers.features, answers.gpu
    assert (machine.lab_mode, machine.provider, machine.power_policy) == (
        "production",
        "auto",
        "never_sleep",
    )
    assert (machine.node_role, features.inference, features.training) == ("full", "auto", "off")
    assert (gpu.install_driver, gpu.vllm_profile) == ("skip", "ada-12g")


def test_validation_errors_stay_on_the_screen(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-wsl2-gpu-kvm"))
    installer = app(context(repo, host), first="machine")

    async def flow(pilot: Pilot[int]) -> None:
        fill(pilot, name="Bad_Name", srv_path="srv")
        await forward(pilot, "machine")
        errors = shown_errors(pilot)
        assert any("lower-case letters" in e for e in errors), errors
        assert any("absolute" in e for e in errors), errors
        fill(pilot, name="pinka-lab", srv_path="/srv/pinka")
        await forward(pilot, "capacity")
        fill(pilot, cpuset_services="0-11", cpuset_targets="8-23", postgres="lots")
        await forward(pilot, "capacity")
        assert "✖ services and targets share CPUs 8-11" in shown_errors(pilot)
        fill(pilot, cpuset_services="0-7", cpuset_targets="8-23", postgres="2048MB")
        fill(pilot, loop_size="10", targets="0", ret_prometheus="90x", ret_tempo="30d")
        await forward(pilot, "capacity")
        assert shown_errors(pilot) == [
            "✖ auto, or at least 20 GiB (at most nine digits)",
            "✖ a whole number from 1 to 40",
            "✖ a whole number with one unit of h, d, w, y, such as 90d",
            "✖ a whole number with one unit of h, such as 720h",
        ]
        fill(pilot, targets="three")
        await forward(pilot, "capacity")
        assert "✖ a whole number from 1 to 40" in shown_errors(pilot)
        # No disk rule of the installer's own: preflight's disk budget judges the
        # size (this fake host answers every plan alike).
        fill(pilot, loop_size="460", targets="2", ret_prometheus="90d", ret_tempo="720h")
        for step in (*STEP5[1:], "researchers"):
            await forward(pilot, step)
        table = pilot.app.screen.query_one("#people", DataTable)
        table.focus()
        await click(pilot, "#remove")
        await pilot.pause()
        await forward(pilot, "researchers")
        await add_researcher(pilot, "pinka-svc", public_key())
        assert any("pinka-" in e for e in shown_errors(pilot)), shown_errors(pilot)
        pilot.app.screen.query_one("#r-name", Input).value = "researcher2"
        pilot.app.screen.query_one("#r-keys", TextArea).text = private_key()
        await click(pilot, "#r-ok")
        await pilot.pause()
        assert any("PRIVATE key" in e for e in shown_errors(pilot)), shown_errors(pilot)
        await click(pilot, "#r-cancel")
        await pilot.pause()
        await add_researcher(pilot, "researcher2", public_key())
        await forward(pilot, "researchers")  # nobody is an admin
        await add_researcher(pilot, "researcher3", public_key(), admin=True)
        await forward(pilot, "remote")
        cast(StepScreen, pilot.app.screen).installer.goto("secrets")
        await settle(pilot)
        fill(pilot, vault1="short", vault2="short")
        await forward(pilot, "secrets")
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD + "x")
        await forward(pilot, "secrets")
        assert shown_errors(pilot)

    drive(installer, flow)
    assert installer.ctx.wizard.answers.researchers_removed == []  # fresh: nobody to lock


def test_an_adopted_tailscale_node_is_shown_as_it_is(repo: Paths) -> None:
    # Name, tag and login read-only; serve needs consent.
    host = FakeHost(preflight("ubuntu2404-baremetal-tailscale-adopted"))
    installer = app(context(repo, host), first="remote")
    installer.ctx.wizard.profile = host.preflight([]).profile

    async def flow(pilot: Pilot[int]) -> None:
        await settle(pilot)
        screen = pilot.app.screen
        text = str(screen.query_one("#adopted", Static).content)
        assert "logged in before pinka, as example-desktop" in text
        assert "Without tag:pinka-lab" in text
        for selector in ("#tag", "#login", "#authkey", "#dns"):
            assert screen.query_one(selector).disabled, selector
        tick(pilot, "serve")
        await forward(pilot, "remote")
        assert any("needs your consent" in e for e in shown_errors(pilot)), shown_errors(pilot)
        tick(pilot, "consent")
        await forward(pilot, "backups")

    drive(installer, flow)
    remote = installer.ctx.wizard.answers.remote_access
    assert remote.grafana_tailscale_serve and remote.tailscale_serve_consent
    assert remote.tailscale_login == "interactive"  # pinka never logs this node in
    assert installer.ctx.wizard.provided.tailscale_authkey == ""


def test_a_shared_host_closes_only_what_the_owner_ticks(repo: Paths) -> None:
    # A checkbox per pre-existing listener and the consent to
    # close the install's session, on a shared host installed over SSH from the LAN.
    host = FakeHost(preflight("ubuntu2404-access-shared", ["--researcher", "researcher1"]))
    installer = app(context(repo, host), first="remote")
    installer.ctx.wizard.profile = host.preflight([]).profile

    async def flow(pilot: Pilot[int]) -> None:
        await settle(pilot)
        screen = pilot.app.screen
        listeners = screen.query_one("#close", SelectionList)
        assert listeners.selected == []
        listeners.select("tcp/8080")
        tick(pilot, "close-path")
        await forward(pilot, "backups")

    drive(installer, flow)
    remote = installer.ctx.wizard.answers.remote_access
    assert (remote.close_listeners, remote.close_install_path) == (["tcp/8080"], True)


def test_without_access_to_close_the_answers_stand(repo: Paths) -> None:
    # A console install on a dedicated host shows neither field and keeps what
    # the answers already say (a consent given at an earlier run, for example).
    host = FakeHost(preflight("ubuntu2404-access-console", ["--researcher", "researcher1"]))
    installer = app(context(repo, host), first="remote")
    installer.ctx.wizard.profile = host.preflight([]).profile
    installer.ctx.wizard.answers.remote_access.close_install_path = True

    async def flow(pilot: Pilot[int]) -> None:
        await settle(pilot)
        assert not pilot.app.screen.query("#close")
        assert not pilot.app.screen.query("#close-path")
        await forward(pilot, "backups")

    drive(installer, flow)
    remote = installer.ctx.wizard.answers.remote_access
    assert (remote.close_listeners, remote.close_install_path) == ([], True)


def test_the_capacity_plan_warns_about_split_smt_cores(repo: Paths) -> None:
    # cpu<n> and cpu<n+12> are the two threads of one core (24 threads).
    cores = [frozenset({n, n + 12}) for n in range(12)]
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), cores=cores)
    installer = app(context(repo, host), first="capacity")
    installer.ctx.wizard.profile = {**host.result.profile, "hardware": {"cpu_threads": 24}}
    accepted_on_preflight(installer.ctx, host)

    def warning(pilot: Pilot[Any]) -> str:
        shown = pilot.app.screen.query_one("#smt-warning", Static)
        return str(shown.content) if shown.display else ""

    async def flow(pilot: Pilot[int]) -> None:
        # The suggestion keeps whole cores together: no warning.
        assert pilot.app.screen.query_one("#cpuset_services", Input).value == "0-3,12-15"
        assert warning(pilot) == ""
        fill(pilot, cpuset_services="0-7", cpuset_targets="8-23")
        await pilot.pause()
        assert warning(pilot).startswith("SMT siblings of one core are split")
        assert "0,12; 1,13; 2,14; 3,15 and 4 more" in warning(pilot)
        # A warning, not an error: the operator may go on.
        await forward(pilot, "capacity_device")

    drive(installer, flow)
    resources = installer.ctx.wizard.answers.resources
    assert (resources.cpuset_services, resources.cpuset_targets) == ("0-7", "8-23")


def test_resume_after_a_wsl_restart(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-wsl2-gpu-kvm"))
    first = FakeRunner([("events-signal75.jsonl", 75)])
    installer = app(context(repo, host, first, machine="pinka-lab"), first="secrets")
    installer.ctx.wizard.answers.machine.name = "pinka-lab"
    installer.ctx.wizard.answers.researchers = [answers_mod.Researcher("researcher1", True)]

    async def flow(pilot: Pilot[int]) -> None:
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        await forward(pilot, "progress")
        signal = pilot.app.screen
        assert isinstance(signal, SignalScreen)
        text = str(signal.query_one(".banner", Static).content)
        assert "wsl --terminate" in text
        saved = state.load(repo.state_file)
        assert saved is not None and (saved.screen, saved.signal) == ("progress", 75)
        assert PASSWORD not in repo.state_file.read_text(encoding="utf-8")
        await click(pilot, "#quit")

    assert drive(installer, flow) == 75

    second = FakeRunner([("events-success.jsonl", 1)])
    again = app(context(repo, host, second, machine="pinka-lab"))

    async def resume(pilot: Pilot[int]) -> None:
        assert pilot.app.screen.query_one("#resume-yes", RadioButton).value
        await pilot.press("ctrl+n")
        await settle(pilot)
        prompt = pilot.app.screen
        assert isinstance(prompt, PasswordPrompt)  # the vault password is never stored
        prompt.query_one("#password", Input).value = "wrong password"
        await click(pilot, "#continue")
        await pilot.pause()
        assert isinstance(pilot.app.screen, PasswordPrompt)
        prompt.query_one("#password", Input).value = PASSWORD
        await click(pilot, "#continue")
        await settle(pilot)
        assert at(pilot) == "progress"
        await progress_to_end(pilot)

    assert drive(again, resume) == 1
    assert second.requests[0].vault_password == PASSWORD
    assert again.ctx.wizard.answers.machine.name == "pinka-lab"


def test_a_failed_run_offers_retry(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    runner = FakeRunner([("events-failure.jsonl", 60), ("events-success.jsonl", 0)])
    ctx = context(repo, host, runner, machine="pinka-lab")
    ctx.wizard.vault_password = PASSWORD
    installer = app(ctx, first="progress")

    async def flow(pilot: Pilot[int]) -> None:
        screen = pilot.app.screen
        failure = str(screen.query_one("#failure", Static).content)
        assert "exit code 60" in failure
        assert "Failed: docker > Start Docker" in failure
        assert "Unable to start service docker" in failure
        assert screen.query_one("#next").disabled
        await click(pilot, "#retry")
        await settle(pilot)
        assert not screen.query_one("#failure", Static).display
        assert not screen.query_one("#next").disabled

    drive(installer, flow)
    assert len(runner.requests) == 2


def test_quit_asks_and_keeps_the_state(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    installer = app(context(repo, host, machine="pinka-lab"), first="machine")

    async def flow(pilot: Pilot[int]) -> None:
        fill(pilot, name="lab-two")
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert isinstance(pilot.app.screen, Confirm)
        await click(pilot, "#cancel")
        await pilot.pause()
        assert at(pilot) == "machine"
        await pilot.press("ctrl+q")
        await pilot.pause()
        await click(pilot, "#yes")

    assert drive(installer, flow) == 77
    saved = state.load(repo.state_file)
    assert saved is not None and saved.screen == "machine"

    again = app(context(repo, FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))))

    async def resume(pilot: Pilot[int]) -> None:
        await forward(pilot, "machine")  # resumes at the saved screen
        assert pilot.app.screen.query_one("#name", Input).value == "lab-two"

    drive(again, resume)


def test_theme_cycles_with_f2(repo: Paths) -> None:
    installer = app(context(repo, FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))))
    seen: list[str] = []

    async def flow(pilot: Pilot[int]) -> None:
        for _ in range(3):
            await pilot.press("f2")
            seen.append(pilot.app.theme)

    drive(installer, flow)
    assert seen == ["textual-light", "pinka-high-contrast", "textual-dark"]


def test_back_keeps_what_was_entered(repo: Paths) -> None:
    installer = app(
        context(repo, FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))), first="machine"
    )

    async def flow(pilot: Pilot[int]) -> None:
        fill(pilot, name="pinka-lab")
        await forward(pilot, "capacity")
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "machine"
        assert pilot.app.screen.query_one("#name", Input).value == "pinka-lab"

    drive(installer, flow)


def test_help_and_greyed_screens(repo: Paths) -> None:
    installer = app(
        context(repo, FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))), first="capacity_serving"
    )

    async def flow(pilot: Pilot[int]) -> None:
        assert pilot.app.screen.query(".greyed")
        assert "step 5/14 · Serving" in str(pilot.app.screen.query_one("#step", Static).content)
        await pilot.press("f1")
        await pilot.pause()
        assert "Help · Serving" in str(pilot.app.screen.query_one(".dialog-title").render())
        await pilot.press("escape")
        await pilot.pause()
        await forward(pilot, "researchers")  # a greyed screen asks nothing

    drive(installer, flow)


def ctx_for(repo: Paths, fixture: str) -> Context:
    return context(repo, FakeHost(preflight(fixture)))


def test_doctor_and_finish(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    ctx = context(repo, host, machine="pinka-lab")
    ctx.wizard.answers.machine.name = "pinka-lab"
    ctx.wizard.answers.researchers = [answers_mod.Researcher("researcher1", True)]
    installer = app(ctx, first="doctor")
    found = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        table = pilot.app.screen.query_one("#checks", DataTable)
        assert table.row_count == 3
        await click(pilot, "#smoke")
        await settle(pilot)
        await forward(pilot, "finish")
        await click(pilot, "#commit")
        await settle(pilot)

    drive(installer, flow)
    assert ["pinka", "doctor", "--json", "--smoke"] in [c[0] for c in host.calls]
    git = [c[0] for c in host.calls if c[0][:1] == ["sudo"]]
    assert git[0][:4] == ["sudo", "-u", "researcher1", "git"]
    assert git[0][-3:] == ["switch", "-C", "machine/pinka-lab"]
    assert "committed on machine/pinka-lab; push it to your private repository" in found


def test_pairing_on_an_inference_node(repo: Paths) -> None:
    host = FakeHost(
        preflight("ubuntu2404-baremetal-nvidia-driver-loaded"),
        replies={
            "pinka pair show": CommandResult(
                0, "Code: 123-456\nPaired with lab node lab-node (abc).\n"
            )
        },
    )
    runner = FakeRunner([("events-success.jsonl", 0)])
    ctx = context(repo, host, runner, machine="gpu-node")
    ctx.wizard.vault_password = PASSWORD
    answers = ctx.wizard.answers
    answers.machine.name = "gpu-node"
    answers.machine.node_role = "inference"
    answers.researchers = [answers_mod.Researcher("researcher1", True)]
    installer = app(ctx, first="finish")

    async def flow(pilot: Pilot[int]) -> None:
        await click(pilot, "#pair-show")
        await settle(pilot)
        assert at(pilot) == "progress"

    drive(installer, flow)
    assert answers.split_inference_peer == "lab-node"
    assert runner.requests[0].options == ["--tags=inference_control,observability,firewall"]
    values = hostvars.load(repo.host_vars("gpu-node").read_text(encoding="utf-8"))
    assert values["inference_lab_node"] == "lab-node"


def test_the_terminal_must_fit() -> None:
    from os import terminal_size  # noqa: PLC0415

    from pinka_installer.tui.app import terminal_problem  # noqa: PLC0415

    assert terminal_problem("dumb", True, terminal_size((120, 40))) == "TERM is dumb"
    assert terminal_problem(None, True, terminal_size((120, 40))) == "TERM is unset"
    assert "not a terminal" in terminal_problem("xterm-256color", False, terminal_size((120, 40)))
    assert terminal_problem("xterm-256color", True, terminal_size((79, 24))) == (
        "the terminal is 79x24, the installer needs 80x24"
    )
    assert terminal_problem("xterm-256color", True, terminal_size((80, 24))) == ""


def test_the_platform_to_replace_comes_from_the_bootstrap_options() -> None:
    from pinka_installer.tui.app import replaced_platform  # noqa: PLC0415

    assert replaced_platform(["--allow-dirty"]) == ""
    assert replaced_platform(["--replace-platform=refplat", "--tags=base"]) == "refplat"


def test_run_refuses_an_unsuitable_terminal(repo: Paths, capsys: Any, monkeypatch: Any) -> None:
    from pinka_installer.tui import app as app_mod  # noqa: PLC0415

    monkeypatch.setenv("TERM", "dumb")
    assert app_mod.run(repo) == 77
    err = capsys.readouterr().err
    assert "TERM is dumb" in err and "docs/how-to/install-without-the-tui.md" in err


def test_answers_file_prefills_the_wizard(repo: Paths, tmp_path: Path) -> None:
    path = tmp_path / "answers.yml"
    loaded = answers_mod.load(repo.infra / "tests" / "answers" / "ci.yml", apply.context(repo))
    path.write_text(answers_mod.dumps(loaded), encoding="utf-8")
    ctx = context(repo, FakeHost(preflight("ubuntu2404-baremetal-no-gpu")), answers=path)
    assert ctx.wizard.answers == loaded


def test_review_shows_a_password_the_vault_generates(repo: Paths) -> None:
    installed(repo)  # its vault has a restic password of the local repository
    data = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
    data["vault_restic_password"] = ""  # as after an install with backups set up later
    repo.vault.write_text(vault.encrypt(data, PASSWORD), encoding="utf-8")
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    ctx = context(repo, host)
    ctx.wizard.vault_password = PASSWORD
    accepted_on_preflight(ctx, host)
    installer = app(ctx, first="review")
    shown: list[str] = []

    async def flow(pilot: Pilot[int]) -> None:
        await pilot.press("ctrl+n")
        await settle(pilot)
        dialog = pilot.app.screen
        assert isinstance(dialog, ShownOnce)
        shown.append(str(dialog.query_one("#secret", Static).content))
        unwritten = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
        assert unwritten["vault_restic_password"] == ""  # nothing is written before that
        await click(pilot, "#stored")
        await click(pilot, "#continue")
        await settle(pilot)
        assert at(pilot) == "progress"

    drive(installer, flow)
    after = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
    assert after["vault_restic_password"] == shown[0] != ""


REFPLAT_REPO = "file:///srv/git/refplat.git"


def test_a_platform_release_is_inspected_reviewed_and_approved(repo: Paths) -> None:
    # The reference platform's manifest: the Platform screen inspects the
    # release alone, the review runs the deployment's checks and needs approval.
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    runner = FakeRunner([("events-success.jsonl", 0)])
    installer = app(context(repo, host, runner, machine="pinka-lab"), first="mode")
    accepted_on_preflight(installer.ctx, host)

    async def flow(pilot: Pilot[int]) -> None:
        for step in ("machine", *STEP5, "researchers", "remote"):
            await forward(pilot, step)
        for step in ("backups", "restore", "platform"):
            await forward(pilot, step)
        pick(pilot, "deploy-platform")
        await pilot.pause()
        fill(
            pilot,
            repo=REFPLAT_REPO,
            ref="refplat-v0.1.0",
            path="tests/reference-platform",
            tag_prefix="refplat-v",
        )
        await forward(pilot, "platform")  # not inspected yet
        assert "✖ press Inspect release: the installer reads it first" in shown_errors(pilot)
        await click(pilot, "#inspect")
        await settle(pilot)
        screen = pilot.app.screen
        needs = str(screen.query_one("#needs", Static).content)
        assert needs.startswith("Release refplat 0.1.0 (python-uv)")
        assert screen.query_one("#secret-ctl-api-token", Input).password  # masked
        await forward(pilot, "platform")  # the required package has no source
        assert "✖ a required package: name its source" in shown_errors(pilot)
        fill(
            pilot,
            content_cases_repo=REFPLAT_REPO,
            content_cases_ref="cases-v1",
            content_cases_path="tests/reference-platform-cases",
            content_cases_tag_prefix="cases-v",
        )
        pilot.app.screen.query_one("#settings-ctl", TextArea).text = "job: nope\n"
        await forward(pilot, "platform_review")
        refused = [str(s.content) for s in pilot.app.screen.query(".banner.bad").results(Static)]
        assert any("platform_settings.ctl" in text for text in refused), refused
        await forward(pilot, "platform_review")  # a refused platform cannot be approved
        assert "✖ the platform is refused: correct it on the Platform screen" in shown_errors(pilot)
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "platform"
        pilot.app.screen.query_one("#settings-ctl", TextArea).text = "job: tunecpu\n"
        await forward(pilot, "platform_review")
        screen = pilot.app.screen
        text = "\n".join(str(s.content) for s in screen.query(Static).results(Static))
        assert "broker: inference-broker as refplat-broker" in text
        assert "tunecpu: 0 GPU, 2 CPUs, memory 4G, 600 s, resumable" in text
        dedicated = [str(s.content) for s in screen.query(".banner.warn").results(Static)]
        assert any("ctl/session" in d for d in dedicated)  # the agent's socket stands out
        await forward(pilot, "platform_review")
        assert "✖ approve the platform to continue" in shown_errors(pilot)
        tick(pilot, "approve")
        for step in ("images", "secrets"):
            await forward(pilot, step)
        fill(pilot, vault1=PASSWORD, vault2=PASSWORD)
        await forward(pilot, "review")
        await forward(pilot, "progress")

    drive(installer, flow)
    assert [full for full, _ in host.inspections] == [False, True, True]
    values = hostvars.load(repo.host_vars("pinka-lab").read_text(encoding="utf-8"))
    assert values["platform"] == {
        "repo": REFPLAT_REPO,
        "ref": "refplat-v0.1.0",
        "path": "tests/reference-platform",
        "tag_prefix": "refplat-v",
    }
    assert values["content"]["cases"]["ref"] == "cases-v1"
    assert values["platform_settings"] == {"ctl": {"job": "tunecpu"}}
    saved = answers_mod.load(repo.answers("pinka-lab"), apply.context(repo))
    assert saved.secrets.platform == {"ctl.api-token": "generate"}
    stored = vault.decrypt(repo.vault.read_text(encoding="utf-8"), PASSWORD)
    assert set(stored["vault_platform_secrets"]["ctl"]) == {"api-token"}
    assert {"refplat_ctl", "refplat_broker", "refplat_migrator"} <= set(
        stored["vault_postgres_passwords"]
    )
    assert installer.ctx.wizard.platform_approved


def test_a_changed_platform_answer_asks_for_a_new_review(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    ctx = context(repo, host, machine="pinka-lab")
    answers = ctx.wizard.answers
    answers.platform = answers_mod.Source(REFPLAT_REPO, "refplat-v0.1.0", "rp", "refplat-v")
    answers.content = {"cases": answers_mod.Source(REFPLAT_REPO, "cases-v1", "cases", "cases-v")}
    installer = app(ctx, first="platform_review")

    async def flow(pilot: Pilot[int]) -> None:
        tick(pilot, "approve")
        await forward(pilot, "images")
        assert ctx.wizard.platform_approved
        answers.platform_settings = {"ctl": {"steps": 3}}  # changed elsewhere
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "platform_review"
        assert not pilot.app.screen.query_one("#approve", Checkbox).value  # reviewed again

    drive(installer, flow)
    assert [full for full, _ in host.inspections] == [True, True]


def test_the_active_platform_is_replaced_only_after_its_name_is_typed(repo: Paths) -> None:
    # The TUI offers replacing the
    # active platform behind a confirmation that names it and asks for its
    # name, exactly like pinka platform purge; without the name nothing changes.
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), active_platform="oldplat")
    ctx = context(repo, host, machine="pinka-lab")
    answers = ctx.wizard.answers
    answers.platform = answers_mod.Source(REFPLAT_REPO, "refplat-v0.1.0", "rp", "refplat-v")
    answers.content = {"cases": answers_mod.Source(REFPLAT_REPO, "cases-v1", "cases", "cases-v")}
    installer = app(ctx, first="platform_review")
    shown = notes(installer)

    async def flow(pilot: Pilot[int]) -> None:
        refused = [str(s.content) for s in pilot.app.screen.query(".banner.bad").results(Static)]
        assert any("platform 'oldplat' is active" in text for text in refused), refused
        await click(pilot, "#replace")
        dialog = pilot.app.screen
        assert isinstance(dialog, TypedConfirm)
        text = "\n".join(str(w.content) for w in dialog.query(Static).results(Static))
        assert "The active platform oldplat is replaced by this release" in text
        assert "pinka platform purge oldplat" in text
        dialog.query_one("#typed", Input).value = "refplat"  # not the active platform's name
        await pilot.pause()
        assert dialog.query_one("#confirm").disabled
        await click(pilot, "#cancel")
        await settle(pilot)
        assert ctx.wizard.replacing() == ""
        assert "Nothing changed: the active platform's name was not typed" in shown
        assert host.replaces == [None]  # no inspection replaced anything
        await forward(pilot, "platform_review")  # still refused
        await click(pilot, "#replace")
        dialog = pilot.app.screen
        dialog.query_one("#typed", Input).value = "oldplat"
        await pilot.pause()
        await click(pilot, "#confirm")
        await settle(pilot)
        assert ctx.wizard.replacing() == "oldplat"
        assert host.replaces[-1] == "oldplat"
        warned = [str(s.content) for s in pilot.app.screen.query(".banner.warn").results(Static)]
        assert any("Replacing the active platform oldplat" in w for w in warned)
        tick(pilot, "approve")
        await forward(pilot, "images")
        options = ctx.wizard.bootstrap_options(ctx.passthrough)
        assert options.count("--replace-platform=oldplat") == 1
        # A changed platform answer drops the confirmation: it was for that release.
        answers.platform_settings = {"ctl": {"steps": 3}}
        assert ctx.wizard.replacing() == ""
        assert not any(o.startswith("--replace-platform") for o in ctx.wizard.bootstrap_options())

    drive(installer, flow)


def test_a_replacement_given_to_bootstrap_is_kept() -> None:
    # --replace-platform keeps working as before: the TUI passes it through once.
    from pinka_installer.tui.model import Wizard  # noqa: PLC0415

    wizard = Wizard()
    passthrough = ["--replace-platform=oldplat"]
    assert wizard.bootstrap_options(passthrough).count("--replace-platform=oldplat") == 1


def test_the_answers_replay_inspects_the_release_first(repo: Paths, tmp_path: Path) -> None:
    # bootstrap.sh --answers with a platform: the release's checks and vault keys
    # come from the platform tool before any file is written.
    from pinka_installer import release  # noqa: PLC0415

    loaded = answers_mod.load(repo.infra / "tests" / "answers" / "ci.yml", apply.context(repo))
    loaded.machine.name = "pinka-lab"
    loaded.platform = answers_mod.Source(REFPLAT_REPO, "refplat-v0.1.0", "rp", "refplat-v")
    loaded.content = {"cases": answers_mod.Source(REFPLAT_REPO, "cases-v1", "cases", "cases-v")}
    loaded.secrets.platform = {"ctl.api-token": "provided"}
    path = tmp_path / "answers.yml"
    path.write_text(answers_mod.dumps(loaded), encoding="utf-8")
    password_file = tmp_path / "vault-pass"
    password_file.write_text(PASSWORD + "\n", encoding="utf-8")
    password_file.chmod(0o600)
    calls: list[tuple[bool, str]] = []

    def fake_inspect(
        answers: answers_mod.Answers, _lock: Path, *, full: bool, replace: str = ""
    ) -> Any:
        calls.append((full, replace))
        from tui_fakes import refplat_inspection  # noqa: PLC0415

        return refplat_inspection(answers, full=full)

    argv = ["--infra", str(repo.infra), "apply", "--answers", str(path)]
    argv += ["--vault-password-file", str(password_file)]
    original = release.inspect
    release.inspect = fake_inspect  # type: ignore[assignment]
    try:
        environ = {
            "PINKA_SECRET_TAILSCALE_AUTHKEY": "authkey-placeholder",
            "PINKA_SECRET_PLATFORM_CTL_API_TOKEN": "token-from-the-environment",
        }
        with patched_environ(environ):
            assert cli.main(argv) == 0
        with patched_environ({"PINKA_SECRET_TAILSCALE_AUTHKEY": "authkey-placeholder"}):
            repo.vault.unlink()
            # The provided secret is missing; bootstrap's --replace-platform reaches the inspection.
            assert cli.main([*argv, "--replace-platform", "other"]) == cli.EXIT_ACTION
    finally:
        release.inspect = original
    assert calls == [(True, ""), (True, "other")]


class patched_environ:  # noqa: N801 - used like a function
    """Set environment variables for a block."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.saved: dict[str, str | None] = {}

    def __enter__(self) -> None:
        import os  # noqa: PLC0415

        for key, value in self.values.items():
            self.saved[key] = os.environ.get(key)
            os.environ[key] = value

    def __exit__(self, *_: object) -> None:
        import os  # noqa: PLC0415

        for key, value in self.saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_uninstall_shows_the_plan_and_needs_the_machine_name(repo: Paths) -> None:
    # The dry run, the backup offer, the
    # typed confirmations, then the same command as bootstrap.sh --uninstall.
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    runner = FakeRunner([("events-success.jsonl", 0)])
    runner.plan["backup"] = True
    installer = app(context(repo, host, runner), first="mode")

    async def flow(pilot: Pilot[int]) -> None:
        pick(pilot, "mode-uninstall")
        await forward(pilot, "uninstall")
        screen = pilot.app.screen
        assert runner.uninstall_calls == [["--dry-run"]]
        assert "Uninstall plan for pinka-lab" in str(screen.query_one("#plan", Static).content)
        assert screen.query_one("#backup", Checkbox).display
        # Nothing is typed: nothing runs.
        await forward(pilot, "uninstall")
        assert any("type the machine name, pinka-lab" in e for e in shown_errors(pilot))
        fill(pilot, confirm="pinka-lab")
        tick(pilot, "purge")
        await settle(pilot)
        assert screen.query_one("#field-confirm-data").display
        fill(pilot, confirm_data="pinka")
        await forward(pilot, "uninstall")
        assert any("not the machine name" in e for e in shown_errors(pilot))
        assert len(runner.uninstall_calls) == 1
        fill(pilot, confirm_data="pinka-lab")
        tick(pilot, "backup", on=False)
        await forward(pilot, "uninstall_run")
        report = str(pilot.app.screen.query_one("#report", Static).content)
        assert "1 failed" in report
        assert "researcher1 is logged in" in report
        assert "/opt/pinka goes when you close the installer" in report
        assert "Reboot the host: uninstall never reboots.\n  the initramfs was rebuilt" in report
        # The kept secrets come first: what grants access to the backups, and
        # how to take it off the host.
        assert "Afterwards:\n  - /var/lib/pinka-kept holds the restic repository's" in report
        assert "grant access to the backups" in report
        assert "shred -u" in report
        assert report.index("/var/lib/pinka-kept holds") < report.index("Delete the node pinka-lab")
        assert "key and settings in /var/lib/pinka-kept/backup/secrets" in report
        # What to do comes before the long list of what was kept.
        assert report.index("Afterwards") < report.index("Kept:")
        await pilot.press("ctrl+n")

    code = drive(installer, flow)
    assert runner.uninstall_calls[1] == [
        "--confirm-machine",
        "pinka-lab",
        "--purge-data",
        "--skip-backup",
    ]
    assert code == 81
    assert runner.requests == []  # no install ran


def test_uninstall_is_offered_only_on_an_installed_host(repo: Paths) -> None:
    host = FakeHost(preflight("ubuntu2404-wsl2-gpu-kvm"))
    installer = app(context(repo, host), first="mode")

    async def flow(pilot: Pilot[int]) -> None:
        assert pilot.app.screen.query_one("#mode-uninstall", RadioButton).disabled

    drive(installer, flow)


def test_a_refused_plan_offers_no_uninstall(repo: Paths) -> None:
    installed(repo)
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"), installed="pinka-lab")
    runner = FakeRunner([("events-success.jsonl", 0)])
    runner.plan["refusal"] = "the record says what pinka installed"
    installer = app(context(repo, host, runner), first="uninstall")

    async def flow(pilot: Pilot[int]) -> None:
        status = str(pilot.app.screen.query_one("#uninstall-status", Static).content)
        assert "refused here: the record says what pinka installed" in status
        assert pilot.app.screen.query_one("#next").disabled
        await pilot.press("ctrl+b")
        await settle(pilot)
        assert at(pilot) == "mode"

    drive(installer, flow)


@pytest.mark.parametrize(("vm_targets", "offered"), [(False, False), (True, True)])
def test_a_vm_blueprint_is_offered_only_where_vm_targets_work(
    repo: Paths, vm_targets: bool, offered: bool
) -> None:
    # The blueprint schema's VM type is "vm" (image-blueprint.schema.json).
    base = repo.images_dir / "base" / "image.yaml"
    vm = repo.images_dir / "vm-desk" / "image.yaml"
    vm.parent.mkdir()
    spec = base.read_text(encoding="utf-8").replace("name: base", "name: vm-desk")
    vm.write_text(spec.replace("type: container", "type: vm"), encoding="utf-8")
    assert "type: vm" in vm.read_text(encoding="utf-8")
    host = FakeHost(preflight("ubuntu2404-baremetal-no-gpu"))
    ctx = context(repo, host, machine="pinka-lab")
    ctx.wizard.profile = copy.deepcopy(host.result.profile)
    ctx.wizard.profile["features"]["vm_targets"] = vm_targets
    installer = app(ctx, first="images")
    seen: list[str] = []

    async def flow(pilot: Pilot[int]) -> None:
        listed = pilot.app.screen.query_one("#blueprints", SelectionList)
        seen.extend(str(listed.get_option_at_index(i).value) for i in range(listed.option_count))

    drive(installer, flow)
    assert "base" in seen
    assert ("vm-desk" in seen) is offered


@pytest.mark.parametrize(
    ("reasons", "shown"),
    [
        (["os", "environment"], " · OS release and environment pending verification"),
        (["os"], " · OS release pending verification"),
        (["environment"], " · environment pending verification"),
        ([], ""),
    ],
)
def test_the_preflight_screen_names_what_is_pending_verification(
    repo: Paths, reasons: list[str], shown: str
) -> None:
    host = FakeHost(preflight("ubuntu2604-baremetal"))
    assert host.result.profile is not None
    # As the compiled matrix has it today; the other cases follow later runs.
    assert host.result.profile["pending_verification_reasons"] == ["os", "environment"]
    host.result.profile["pending_verification_reasons"] = reasons
    installer = app(context(repo, host))

    async def flow(pilot: Pilot[int]) -> None:
        await forward(pilot, "preflight")
        line = str(pilot.app.screen.query_one("#outcome", Static).content)
        assert line.startswith(f"Outcome: supported · tier supported{shown} · provider"), line

    drive(installer, flow)
