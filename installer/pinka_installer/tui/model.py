"""The installer's state between screens.

:class:`Wizard` holds the answers and everything that must not reach a file
or the resume state: entered secrets, the vault password, pasted keys. Only
:meth:`Wizard.resume_data` is persisted, and it never contains a secret.
Suggestions (CPU split, Postgres memory, vLLM profile, fitting models) are
pure functions so the tests can check them.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML

from pinka_installer import answers as answers_mod
from pinka_installer import groupvars, hostvars, keys, validators, vault
from pinka_installer import release as release_mod
from pinka_installer.answers import Answers
from pinka_installer.paths import Paths

# The wizard's screens (steps 1-14); 15-17 follow the install.
STEPS = (
    ("welcome", "Welcome"),
    ("preflight", "Preflight"),
    ("mode", "Install mode"),
    ("machine", "Machine"),
    ("capacity", "Capacity plan"),
    ("researchers", "Researchers"),
    ("remote", "Remote access"),
    ("backups", "Data & backups"),
    ("restore", "Restore"),
    ("platform", "Platform"),
    ("platform_review", "Platform review"),
    ("images", "Golden images"),
    ("secrets", "Secrets & vault"),
    ("review", "Review"),
)
STEP_NAMES = tuple(name for name, _ in STEPS)
# The capacity plan's sub-steps: pages after its main one, counted as its step.
SUB_PAGES = (
    ("capacity_device", "Storage device"),
    ("capacity_driver", "NVIDIA driver"),
    ("capacity_serving", "Serving"),
)
PAGE_STEP = {name: "capacity" for name, _ in SUB_PAGES}
# Every page of the wizard in order.
PAGES = tuple(
    page
    for name in STEP_NAMES
    for page in ((name, *(n for n, _ in SUB_PAGES)) if name == "capacity" else (name,))
)
# Screens the capacity plan replaced: a resume state that names one goes on there.
REPLACED = {"resources": "capacity", "storage": "capacity", "gpu": "capacity"}
AFTER_STEPS = {
    "progress": "Install progress",
    "doctor": "Doctor",
    "finish": "Finish",
    "uninstall": "Uninstall",
    "uninstall_run": "Uninstall progress",
}
# install_nvidia_driver's modes (preflight's --nvidia-driver choices).
DRIVER_MODES = ("auto", "manual", "skip")
CONSENTS = ("accept_degraded", "accept_experimental", "force_unsupported", "accept_mok_enrollment")


def page_label(name: str) -> str:
    """A page as the Resume button names it, such as ``step 5 · Storage device``.

    Args:
        name: A screen name (an old one the capacity plan replaced, too).

    Returns:
        The step and title of a wizard page, else the screen's title.
    """
    name = REPLACED.get(name, name)
    titles = {**dict(STEPS), **dict(SUB_PAGES)}
    step = PAGE_STEP.get(name, name)
    if step in STEP_NAMES and name in titles:
        return f"step {STEP_NAMES.index(step) + 1} · {titles[name]}"
    return AFTER_STEPS.get(name, name)


MIN_VAULT_PASSWORD = 12
# Strength meter: lengths and character classes (lower, upper, digit, other) that count.
GOOD_LENGTH = 16
LONG_LENGTH = 24
MIXED = 3


@dataclass
class Wizard:
    """Everything the screens collect.

    Attributes:
        answers: The non-secret choices (the answers file).
        profile: The host profile from preflight.
        preflight_exit: Preflight's exit code.
        consents: Overrides the operator granted (accept_degraded, ...).
        public_keys: Researchers' checked SSH keys (name to keys).
        provided: Secrets the operator entered (memory only).
        vault_password: The vault password (memory only).
        restic_acknowledged: The operator stored the generated restic password.
        mok_password: One-time MOK password (memory only; bootstrap reads it from its
            standard input and gives it to mokutil).
        nvidia_driver: The driver setting the Preflight screen judges with: empty
            until it decides, or, with Secure Boot and no driver, the capacity plan's
            choice (preflight then uses auto). The capacity plan's runs take the
            answers' setting (:meth:`plan_args`).
        build_images_now: Build the chosen golden images during the install.
        installed: A lab is installed on this host (modify mode is offered).
        extra_files: Files the screens prepared besides the plan (models.lock.yml).
        release: The platform release inspected alone (step 10), for
            ``release_source``.
        release_source: The release source the inspection was made for.
        review: The deployment's own checks of every platform answer (step 11).
        review_key: The platform answers the review was made for.
        platform_approved: The operator approved the reviewed platform.
        replace_platform: The active platform the operator confirmed replacing
            by typing its name (memory only; the TUI's ``--replace-platform``).
        replace_key: The platform answers that confirmation was made for; a
            change of them drops it.
        uninstall: The operator chose to uninstall on the Install mode screen
            (never an answers mode: uninstall is not replayed from a file).
        uninstall_options: The confirmed uninstall's options (memory only).
        profile_changes: How the Review screen's host profile differs from the one
            the last bootstrap stored, in outcome, provider or features (bootstrap's
            comparison): the install then accepts them with ``--refresh-profile``
            (memory only; empty when they match or none is stored).
        install_held: What holds an install, a restore or a modification on the
            Preflight screen of a host with a lab installed, which goes on to the
            Install mode screen for Uninstall (kept in the resume state, so a
            resumed wizard holds them too, until the Preflight screen no longer
            does; empty when nothing holds one).
        capacity: Preflight's host profile of the capacity plan's last run (the
            plan of the choices then); empty until the capacity plan ran.
        degraded_accepted: What the operator accepted as degraded, line by line
            (:func:`capacity.degraded`), on the Preflight screen or the capacity
            plan; the capacity plan asks again for anything else (memory only: a
            resumed wizard asks again).
    """

    answers: Answers = field(default_factory=Answers)
    profile: dict[str, Any] = field(default_factory=dict)
    preflight_exit: int | None = None
    consents: set[str] = field(default_factory=set)
    public_keys: dict[str, keys.KeyCheck] = field(default_factory=dict)
    provided: vault.Provided = field(default_factory=vault.Provided)
    vault_password: str = field(default="", repr=False)
    restic_acknowledged: bool = False
    mok_password: str = field(default="", repr=False)
    nvidia_driver: str = ""
    build_images_now: bool = True
    installed: bool = False
    extra_files: dict[str, str] = field(default_factory=dict)
    release: release_mod.Inspection | None = None
    release_source: tuple[str, ...] = ()
    review: release_mod.Inspection | None = None
    review_key: str = ""
    platform_approved: bool = False
    replace_platform: str = ""
    replace_key: str = ""
    uninstall: bool = False
    uninstall_options: list[str] = field(default_factory=list)
    profile_changes: list[str] = field(default_factory=list)
    install_held: list[str] = field(default_factory=list)
    capacity: dict[str, Any] = field(default_factory=dict)
    degraded_accepted: set[str] = field(default_factory=set)

    def replacing(self) -> str:
        """The confirmed replacement, while the platform answers are the confirmed ones."""
        if self.replace_platform and self.replace_key == release_mod.review_key(self.answers):
            return self.replace_platform
        return ""

    @property
    def platform_needs(self) -> release_mod.Needs:
        """The vault keys the reviewed platform release needs (none without one)."""
        if not self.answers.has_platform or self.review is None or not self.review.ok:
            return release_mod.Needs()
        return self.review.needs

    # --- host facts ------------------------------------------------------------------

    @property
    def provider(self) -> str:
        """The detected provider (baremetal, vm, wsl2) or empty."""
        return str(self.profile.get("provider") or "")

    @property
    def is_wsl(self) -> bool:
        """Whether the host is WSL2."""
        return self.provider == "wsl2"

    @property
    def access(self) -> dict[str, Any]:
        """The access to the host before pinka, as preflight saw it."""
        return dict(self.profile.get("access") or {})

    @property
    def tailscale_adopted(self) -> dict[str, Any]:
        """A Tailscale node logged in before pinka, as preflight saw it; empty otherwise.

        pinka uses such a node as it is: no login, no new
        host name, tags or settings, and tailscale serve only with consent.
        """
        node = (self.profile.get("components") or {}).get("tailscale") or {}
        return dict(node) if node.get("origin") == "pre-existing" else {}

    @property
    def gpu(self) -> dict[str, Any]:
        """The profile's GPU section."""
        return dict(self.profile.get("gpu") or {})

    @property
    def has_gpu(self) -> bool:
        """Whether a GPU is present (usable or not)."""
        return bool(self.gpu.get("present"))

    @property
    def cpu_threads(self) -> int | None:
        """Effective CPU threads."""
        hardware = self.profile.get("hardware") or {}
        value = hardware.get("cpu_threads_effective") or hardware.get("cpu_threads")
        return int(value) if value else None

    @property
    def memory_gib(self) -> float | None:
        """Memory in GiB."""
        value = (self.profile.get("hardware") or {}).get("memory_gib")
        return float(value) if value else None

    @property
    def secure_boot(self) -> bool:
        """Whether Secure Boot is enabled."""
        return (self.profile.get("capabilities") or {}).get("secure_boot") == "enabled"

    @property
    def gpu_unsupported(self) -> bool:
        """Whether no driver would be installed for the NVIDIA GPU.

        A GPU without a loaded driver that the open kernel module of the pinned
        driver does not support (preflight's ``open_module_drivers`` is empty)
        is no usable GPU: bootstrap installs no driver for it and the lab
        installs without the GPU features.
        """
        gpu = self.gpu
        return (
            not self.is_wsl
            and gpu.get("vendor") == "nvidia"
            and bool(gpu.get("present"))
            and gpu.get("driver_state") != "loaded"
            and not gpu.get("open_module_drivers")
        )

    @property
    def mok_enrollment_needed(self) -> bool:
        """Whether Secure Boot is on and the NVIDIA driver is missing.

        The driver can then only be installed with a Machine Owner Key enrolled
        at the next boot, which needs the operator's consent; never for a GPU
        no driver would be installed for.
        """
        gpu = self.gpu
        return (
            self.secure_boot
            and not self.is_wsl
            and gpu.get("vendor") == "nvidia"
            and bool(gpu.get("present"))
            and gpu.get("driver_state") == "not_installed"
            and not self.gpu_unsupported
        )

    @property
    def storage_backend(self) -> str:
        """The Incus pool's driver from preflight: lvm, or empty without dm_thin_pool."""
        return str(self.profile.get("storage_backend") or "")

    # --- what bootstrap needs -------------------------------------------------------

    def preflight_args(self) -> list[str]:
        """Preflight options for the operator's driver choices so far.

        Returns:
            ``--nvidia-driver`` once a screen decided it, and
            ``--accept-mok-enrollment`` with that consent.
        """
        args = ["--nvidia-driver", self.nvidia_driver] if self.nvidia_driver in DRIVER_MODES else []
        if "accept_mok_enrollment" in self.consents:
            args.append("--accept-mok-enrollment")
        return args

    def plan_args(self) -> list[str]:
        """The driver options of bootstrap's own preflight run for these answers.

        The capacity plan and the Review run preflight with them. Bootstrap's run
        also takes the lab's own options (ports, the pool device, ...) and the
        operator's pass-through options, which these runs do not see.

        Returns:
            ``--nvidia-driver`` with the mode host_vars will hold, as bootstrap passes
            it, and ``--accept-mok-enrollment`` with that consent.
        """
        # A mode no dropdown offers (read from a file, refused on its field) is left
        # out: preflight refuses an option it does not take.
        mode = self.answers.gpu.install_driver
        args = ["--nvidia-driver", mode] if mode in DRIVER_MODES else []
        if "accept_mok_enrollment" in self.consents:
            args.append("--accept-mok-enrollment")
        return args

    def bootstrap_options(self, passthrough: Iterable[str] = ()) -> list[str]:
        """Options of the non-interactive bootstrap the TUI runs.

        Args:
            passthrough: Options the operator gave the first bootstrap.

        Returns:
            Options, without duplicates.
        """
        options = list(passthrough)
        for consent in sorted(self.consents):
            flag = "--" + consent.replace("_", "-")
            if flag not in options:
                options.append(flag)
        if self.answers.mode == "restore" and "--restore" not in options:
            options.append("--restore")
        if self.mok_password and "--mok-password-stdin" not in options:
            options.append("--mok-password-stdin")
        if self.profile_changes and "--refresh-profile" not in options:
            options.append("--refresh-profile")
        replacing = self.replacing()
        if replacing and not any(o.startswith("--replace-platform") for o in options):
            options.append(f"--replace-platform={replacing}")
        if not self.build_images_now and self.answers.images_build:
            skip = [o for o in options if o.startswith("--skip-tags=")]
            if skip:
                options[options.index(skip[0])] = skip[0] + ",images"
            else:
                options.append("--skip-tags=images")
        return options

    def resume_data(self) -> dict[str, Any]:
        """What the resume state keeps: the answers, the consents and the held install.

        No secret.

        Returns:
            JSON-serializable data.
        """
        return {
            "answers": self.answers.to_dict(),
            "consents": sorted(self.consents),
            "build_images_now": self.build_images_now,
            "install_held": list(self.install_held),
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        """Continue from the resume state.

        Args:
            data: From :meth:`resume_data`.
        """
        loaded = data.get("answers")
        # answers saved mid-wizard are incomplete (no machine name yet, ...): only the
        # Review screen checks them against the schema
        if isinstance(loaded, dict):
            try:
                self.answers = Answers.from_dict(loaded)
            except (KeyError, TypeError, ValueError):
                self.answers = Answers()  # an unreadable state starts over
        self.consents = {c for c in data.get("consents", []) if c in CONSENTS}
        self.build_images_now = bool(data.get("build_images_now", True))
        held = data.get("install_held")
        self.install_held = [str(h) for h in held] if isinstance(held, list) else []


def existing_answers(paths: Paths, machine: str) -> Answers:
    """The answers of an installed machine (modify mode).

    The answers file is the base; host_vars and the researchers of
    ``group_vars/all/main.yml`` win where they differ, since an operator may
    have edited them by hand since.

    Args:
        paths: Installer paths.
        machine: The installed machine.

    Returns:
        The answers, in modify mode.
    """
    try:
        loaded = answers_mod.load(paths.answers(machine))
    except (OSError, answers_mod.AnswersError):
        loaded = Answers()
        loaded.machine.name = machine
    host_vars = paths.host_vars(machine)
    if host_vars.exists():
        loaded = hostvars.to_answers(hostvars.load(host_vars.read_text(encoding="utf-8")), loaded)
    if paths.group_vars_main.exists():
        found, removed = groupvars.researchers(paths.group_vars_main.read_text(encoding="utf-8"))
        if found:
            loaded.researchers, loaded.researchers_removed = found, removed
    loaded.mode = "modify"
    return loaded


# --- suggestions ------------------------------------------------------------------------


def suggest_cpusets(threads: int | None, cores: Iterable[Iterable[int]] = ()) -> tuple[str, str]:
    """Split the CPUs between lab services and Incus targets (about 30 % for services).

    With the host's SMT siblings the split takes whole cores, lowest first, so
    no core is shared between the two sets.

    Args:
        threads: CPU threads.
        cores: The CPUs of each core with more than one thread.

    Returns:
        ``(cpuset_services, cpuset_targets)``; empty strings when unknown or too few CPUs.
    """
    minimum = 4
    if not threads or threads < minimum:
        return "", ""
    wanted = max(2, round(threads * 0.3))
    every = set(range(threads))
    groups = {cpu: frozenset([cpu]) for cpu in every}
    for core in cores:
        group = frozenset(core) & every
        for cpu in group:
            groups[cpu] = group
    services: set[int] = set()
    for group in sorted(set(groups.values()), key=min):
        if len(services) >= wanted:
            break
        services |= group
    if len(services) >= threads:
        return "", ""
    return validators.format_cpuset(services), validators.format_cpuset(every - services)


def suggest_postgres(memory_gib: float | None) -> str:
    """Postgres shared_buffers: 64 MiB per GiB of memory, between 128 MB and 4 GB.

    Args:
        memory_gib: Memory.

    Returns:
        Such as ``2048MB``; empty when unknown (the role derives it then).
    """
    if not memory_gib:
        return ""
    return f"{min(max(int(memory_gib * 64), 128), 4096)}MB"


def load_profiles(directory: Path) -> dict[str, dict[str, Any]]:
    """The vLLM serving profiles.

    Args:
        directory: ``vllm/profiles/``.

    Returns:
        Name to profile.
    """
    safe = YAML(typ="safe")
    return {
        p.stem: safe.load(p.read_text(encoding="utf-8")) for p in sorted(directory.glob("*.yml"))
    }


def suggest_profile(serving: Mapping[str, Any]) -> str:
    """The serving profile preflight suggests for the GPU.

    Preflight decides it (the largest minimum that fits the GPU's memory, with
    the GPU's compute capability); the installer only shows it.

    Args:
        serving: The host profile's ``requirements.serving``.

    Returns:
        The profile name, or empty when none fits.
    """
    return str(serving.get("suggested_profile") or "")


@dataclass(frozen=True)
class ModelChoice:
    """A model the capacity plan offers.

    Attributes:
        id: Id in the model list or in models.lock.yml.
        hf_repo: Repository.
        license: License.
        gated: Needs a token.
        fits: Why it does not fit the profile, or empty if it fits.
        pinned: Already in models.lock.yml.
        entry: The model list's entry.
    """

    id: str
    hf_repo: str
    license: str
    gated: bool
    fits: str
    pinned: bool
    entry: Mapping[str, Any]


def model_choices(
    known: Mapping[str, Any],
    lock_ids: Iterable[str],
    profile: str,
    serving: Mapping[str, Any],
) -> list[ModelChoice]:
    """The models of models.catalog.yml with whether they fit the profile and the GPU.

    Whether a model fits is preflight's answer (``requirements.serving``);
    models.catalog.yml gives what the screen shows of each model.

    Args:
        known: ``models.catalog.yml`` (the models the capacity plan offers).
        lock_ids: Ids already in ``models.lock.yml``.
        profile: The chosen serving profile.
        serving: The host profile's ``requirements.serving``.

    Returns:
        Fitting, non-gated models first.
    """
    pinned = set(lock_ids)
    fits_by_model = serving.get("models") or {}
    choices = []
    for entry in known.get("models") or []:
        fit = (fits_by_model.get(str(entry["id"])) or {}).get(profile)
        if fit is None:
            reason = f"no settings for profile {profile}"
        elif fit["fits"] is None:
            reason = "GPU memory unknown"
        elif not fit["fits"]:
            # The deciding need, the model's estimate or the profile's minimum,
            # rounded up as preflight's messages round it.
            minimum = ((serving.get("profiles") or {}).get(profile) or {}).get("min_vram_gib", 0)
            need = max(float(fit["expected_vram_gib"]), float(minimum))
            reason = f"needs {math.ceil(round(need * 10, 6)) / 10:.1f} GiB"
        else:
            reason = ""
        choices.append(
            ModelChoice(
                id=str(entry["id"]),
                hf_repo=str(entry.get("hf_repo", "")),
                license=str(entry.get("license", "")),
                gated=bool(entry.get("gated", False)),
                fits=reason,
                pinned=str(entry["id"]) in pinned,
                entry=entry,
            )
        )
    return sorted(choices, key=lambda c: (bool(c.fits), c.gated, c.id))


def password_strength(password: str) -> tuple[int, str]:
    """A rough strength meter for the vault password.

    Args:
        password: The password.

    Returns:
        A score from 0 to 4 and a word for it.
    """
    classes = sum(
        any(test(c) for c in password)
        for test in (str.islower, str.isupper, str.isdigit, lambda c: not c.isalnum())
    )
    length = len(password)
    score = (
        0
        if length < MIN_VAULT_PASSWORD
        else min(4, 1 + (length >= GOOD_LENGTH) + (length >= LONG_LENGTH) + (classes >= MIXED))
    )
    return score, ("too short", "weak", "fair", "good", "strong")[score]


def vault_password_problem(first: str, second: str) -> str | None:
    """Check a new vault password entered twice.

    Args:
        first: The password.
        second: Its repetition.

    Returns:
        The problem, or None.
    """
    if len(first) < MIN_VAULT_PASSWORD:
        return f"at least {MIN_VAULT_PASSWORD} characters"
    if first != second:
        return "the two entries differ"
    return None


def acl_snippet(tag: str) -> str:
    """The tailnet ACL lines the lab needs (shown with a copy action on step 7, Remote access).

    Args:
        tag: The machine's tag.

    Returns:
        A HuJSON snippet for the tailnet policy file.
    """
    return (
        "// Tailnet policy: let the researchers' devices reach the lab (SSH and the serve port).\n"
        f'"tagOwners": {{"{tag}": ["autogroup:admin"]}},\n'
        '"acls": [\n'
        f'  {{"action": "accept", "src": ["autogroup:member"], "dst": ["{tag}:22", "{tag}:443"]}}\n'
        "]"
    )


def adopted_text(node: Mapping[str, Any], tag: str) -> str:
    """What the Remote access screen says about a Tailscale node logged in before pinka.

    Args:
        node: The node as preflight saw it (``components.tailscale``).
        tag: The lab's tag.

    Returns:
        The explanation, with the node's recorded name and tags.
    """
    tags = ", ".join(str(t) for t in node.get("tags") or []) or "none"
    return (
        f"Tailscale was logged in before pinka, as {node.get('hostname') or 'unknown'} "
        f"(tags: {tags}). pinka uses the node as it is: no login, no new host name, tags "
        "or settings, and uninstall never logs it out.\n"
        f"Without {tag} the tailnet ACL has to name the node another way, and when its key "
        "expires (a personal account's key does) the lab leaves the tailnet until you sign "
        "in again; doctor warns about both."
    )


def interface_problems(names: Iterable[str]) -> list[str]:
    """Check interface names (multi-select of the remote-access screen).

    Args:
        names: Interface names.

    Returns:
        One message per bad name.
    """
    return [f"{n}: {e}" for n in names if (e := validators.interface(n))]


WILDCARD_ADDRESSES = ("0.0.0.0", "::")  # noqa: S104 - addresses read from the host profile
DOCKER_PROXY = "docker-proxy"


def install_path(access: Mapping[str, Any]) -> dict[str, Any] | None:
    """The install's access path: an SSH session from outside the tailnet.

    Args:
        access: The host profile's ``access``.

    Returns:
        The session (``address``, ``port``, ``user``), or None for an install on
        the console or over the tailnet.
    """
    session = access.get("session") or {}
    if session.get("via") != "ssh" or session.get("tailnet"):
        return None
    return dict(session)


def closable_listeners(access: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The pre-existing listeners the Remote access screen offers to close, on a shared host.

    The ones the strict policy admits anyway (DHCP clients, Tailscale's port)
    and the ports Docker publishes for containers (forwarded to the container,
    so the firewall cannot close them) are not offered.

    Args:
        access: The host profile's ``access``.

    Returns:
        ``(name, label)`` per listener name (``tcp/8080``), in the profile's order.
    """
    if access.get("host") != "shared":
        return []
    path = install_path(access)
    found: dict[str, list[str]] = {}
    serves_path: set[str] = set()
    published = {
        f"{item['proto']}/{item['port']}"
        for item in access.get("listeners") or []
        if item.get("process") == DOCKER_PROXY
    }
    for item in access.get("listeners") or []:
        name = f"{item['proto']}/{item['port']}"
        if item.get("admitted") or name in published:
            continue
        address = str(item["address"])
        where = "every address" if address in WILDCARD_ADDRESSES else address
        if item.get("interface"):
            where += f" of {item['interface']}"
        process = item.get("process") or "unknown process"
        shown = f"{where} ({process})"
        if shown not in found.setdefault(name, []):
            found[name].append(shown)
        if (
            path is not None
            and name == f"tcp/{path.get('port')}"
            and (address in WILDCARD_ADDRESSES or address == path.get("address"))
        ):
            serves_path.add(name)
    return [
        (
            name,
            f"{name} on {', '.join(places)}"
            + (": only with the install session" if name in serves_path else ""),
        )
        for name, places in found.items()
    ]


def published_ports(access: Mapping[str, Any]) -> list[str]:
    """The ports Docker publishes for containers, which pinka's firewall cannot close.

    Args:
        access: The host profile's ``access``.

    Returns:
        Their names (``tcp/9000``), sorted.
    """
    return sorted(
        {
            f"{item['proto']}/{item['port']}"
            for item in access.get("listeners") or []
            if item.get("process") == DOCKER_PROXY and access.get("host") == "shared"
        }
    )
