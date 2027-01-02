"""``pinka doctor --smoke``: one throwaway target per golden image.

For every blueprint the lab knows, the newest image is launched in the
project ``main`` on a fresh run network without NAT (named ``r-<12 chars>``
like the platform's, with the run ACL) and with the OTLP proxy device and the
resource attributes the platform would give it. Then systemd must be up, the
blueprint's services active, its telemetry must reach Loki under the
throwaway run ID, and neither the internet nor the lab's services may be
reachable from inside. Everything is deleted afterwards, also on failure.

On an SELinux host, the last check then fails on every AVC denial the audit
log recorded since the first throwaway target was started.
"""

from __future__ import annotations

import datetime as dt
import re
import time
import uuid
from collections.abc import Callable, Container
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from pinka_lab import golden
from pinka_lab.doctor import Check, Context, Outcome, failed, passed, skipped
from pinka_lab.system import Result, System

LAB_PORTS = (8181, 18700, 18701, 18702, 18703, 18704)
MISSING = (126, 127)  # command not executable or not found (in the target, or ausearch)
AVC_CHECK = "selinux.avc"
SELINUX_ENFORCE = "/sys/fs/selinux/enforce"
WINDOW = "smoke.window_start"  # memo key: when the first throwaway target was started
AVC_TYPES = "AVC,USER_AVC"  # the kernel's and userspace object managers' (systemd, D-Bus) denials
NO_MATCHES = ("", "<no matches>")  # ausearch's stderr with exit 1 when nothing matched
SHOWN = 5  # denials named in the detail; the rest are counted
# A record, with the node name auditd's name_format (or a forwarded record) puts first.
_RECORD = re.compile(r"^(?:node=\S+ )?type=(AVC|USER_AVC) msg=audit\((\d+(?:\.\d+)?):\d+\): (.*)$")
_DENIED = re.compile(r"avc:\s+denied\s+\{([^}]*)\}")
# The contexts and the class, which both the kernel and libselinux write as one run
# "scontext=.. tcontext=.. tclass=..". Every place it starts counts (overlapping
# matches) and the last is taken: what a caller wrote before it (a file's name or
# path; a path or command line in a userspace record) cannot hide it, and what the
# kernel writes after it (srawcon=, trawcon=) is hex-encoded if it holds a space.
# Not when a long command line pushes the run out of a userspace record: libselinux
# writes the record into 1024 bytes, and the detail then shows "?" or what the caller
# wrote.
_CONTEXTS = re.compile(r"(?=(?<!\S)scontext=(\S+) tcontext=(\S+) tclass=([^\s']+))")
# The object manager of a userspace record, which libaudit writes after the message.
_EXE = re.compile(r'(?=(?<!\w)exe=("[^"]*"|[^\s\']+))')
# A kernel record names the process first, before the object's name or path.
_COMM = re.compile(r'\bfor\s+pid=\d+\s+comm=("[^"]*"|\S+)')
SHOWN_CHARS = 300  # of a line or a message ausearch printed
VALUE_CHARS = 120  # of one value from a record


def _incus(system: System, *args: str, timeout: float = 120.0) -> Any:  # noqa: ANN401 - command result
    return system.run(["incus", *args], timeout=timeout)


def newest_alias(
    images: list[dict[str, Any]], blueprint: str, accepted: Container[str] | None = None
) -> str | None:
    """The alias of a blueprint's newest version.

    Args:
        images: ``incus image list --format json``.
        blueprint: Blueprint name.
        accepted: Only these aliases (the golden ones), or None for all.

    Returns:
        ``<blueprint>/<version>`` with the highest version, or None.
    """
    versions = []
    for image in images:
        for alias in image.get("aliases") or []:
            name, _, version = str(alias.get("name", "")).partition("/")
            if accepted is not None and alias.get("name") not in accepted:
                continue
            if name == blueprint and version:
                try:
                    versions.append((tuple(int(p) for p in version.split(".")), alias["name"]))
                except ValueError:
                    continue
    return max(versions)[1] if versions else None


def short_id() -> str:
    """Twelve random hexadecimal digits, which name one throwaway target's objects."""
    return uuid.uuid4().hex[:12]


def instance_name(short: str) -> str:
    """The throwaway target's name: every running target can read it, so it tells nothing."""
    return f"t-{short}"


def smoke_one(ctx: Context, blueprint: dict[str, Any], alias: str) -> Outcome:
    """Launch one throwaway target, check it, and delete it.

    Args:
        ctx: Check context.
        blueprint: ``{"name", "type", "nesting", "services"}`` from the lab description.
        alias: Image alias to launch.

    Returns:
        The outcome.
    """
    system = ctx.system
    ctx.memo.setdefault(WINDOW, system.now())
    short = short_id()
    run_id = f"smoke-{short}"
    network = f"r-{short}"
    instance = instance_name(short)
    project = str(ctx.config.get("images", "bench_project", default="main"))
    acl = str(ctx.config.get("incus", "run_acl", default="pinka-run-default"))
    problems: list[str] = []
    try:
        created = _incus(
            system,
            "network",
            "create",
            network,
            "ipv4.address=auto",
            "ipv4.nat=false",
            "ipv6.address=none",
            f"security.acls={acl}",
        )
        if not created.ok:
            return failed(f"cannot create {network}: {created.stderr.strip()}")
        launched = _incus(
            system,
            "launch",
            alias,
            instance,
            "--project",
            project,
            "--profile",
            "target-container",
            "--network",
            network,
            "--config",
            f"security.nesting={'true' if blueprint.get('nesting') else 'false'}",
            "--config",
            f"environment.OTEL_RESOURCE_ATTRIBUTES=pinka.probe_id={run_id},pinka.node=smoke",
            timeout=300,
        )
        if not launched.ok:
            return failed(f"cannot launch {alias}: {launched.stderr.strip()}")
        proxy = _incus(
            system,
            "config",
            "device",
            "add",
            instance,
            "otlp",
            "proxy",
            "--project",
            project,
            "listen=tcp:127.0.0.1:4317",
            "connect=tcp:127.0.0.1:4317",
            "bind=instance",
        )
        if not proxy.ok:
            problems.append(f"proxy device: {proxy.stderr.strip()}")
        problems += _inside_checks(ctx, project, instance, network, blueprint)
        # The agent reads the journal from its own start on, and writes nothing itself.
        line = _incus(system, "exec", "--project", project, instance, "--", "logger", "smoke test")
        if not line.ok:
            problems.append(f"cannot write to the journal: {line.stderr.strip()}")
        problems += _telemetry(ctx, run_id)
    finally:
        _incus(system, "delete", "--project", project, "--force", instance)
        _incus(system, "network", "delete", network)
    if problems:
        return failed(f"{alias}: " + "; ".join(problems))
    return passed(f"{alias}: systemd up, services active, telemetry tagged, isolated")


def _inside_checks(
    ctx: Context, project: str, instance: str, network: str, blueprint: dict[str, Any]
) -> list[str]:
    system = ctx.system

    def inside(*argv: str, timeout: float = 60.0) -> Any:  # noqa: ANN401 - command result
        return _incus(system, "exec", "--project", project, instance, "--", *argv, timeout=timeout)

    problems = []
    state = inside("systemctl", "is-system-running", "--wait", timeout=300).stdout.strip()
    if state != "running":
        failed_units = inside("systemctl", "--failed", "--no-legend", "--plain").stdout.split()
        problems.append(
            f"systemd is {state or 'unknown'} ({', '.join(failed_units[:3]) or 'no failed units'})"
        )
    for service in blueprint.get("services", []):
        if inside("systemctl", "is-active", service).stdout.strip() != "active":
            problems.append(f"{service} is not active")
    egress = inside("curl", "-sS", "-m", "5", "-o", "/dev/null", "https://example.com/")
    if egress.returncode in MISSING:
        problems.append("curl is missing in the image; egress not tested")
    elif egress.ok:
        problems.append("the internet is reachable")
    gateway = _incus(system, "network", "get", network, "ipv4.address").stdout.strip().split("/")[0]
    if not gateway:
        problems.append(f"{network} has no IPv4 address; isolation from the host not tested")
    for port in LAB_PORTS if gateway else ():
        probe = inside("nc", "-z", "-w", "3", gateway, str(port))
        if probe.returncode in MISSING:
            problems.append("nc is missing in the image; isolation from the host not tested")
            break
        if probe.ok:
            problems.append(f"the lab host answers on {gateway}:{port}")
    return problems


def _telemetry(ctx: Context, run_id: str) -> list[str]:
    loki = ctx.config.get("observability", "loki")
    if not loki:
        return []
    start = int(ctx.system.now().timestamp()) - 600
    query = quote(f'{{service_name=~".+"}} | pinka_probe_id="{run_id}"', safe="")
    url = f"{loki}/loki/api/v1/query_range?start={start}&query={query}"
    deadline = time.monotonic() + float(
        ctx.config.get("observability", "smoke_wait_seconds", default=120)
    )
    while True:
        response = ctx.system.http("GET", url)
        result = (((response.json() or {}).get("data") or {}).get("result")) or []
        if result:
            return []
        if time.monotonic() > deadline:
            return [f"no log line tagged {run_id} reached Loki"]
        time.sleep(float(ctx.config.get("observability", "poll_seconds", default=5)))


def _runner(blueprint: dict[str, Any]) -> Callable[[Context], Outcome]:
    def run(ctx: Context) -> Outcome:
        if not ctx.config.runs_lab:
            return skipped("no Incus on this node")
        if blueprint.get("type") == "vm":
            if not ctx.config.feature("vm_targets"):
                return skipped("VM blueprint, and vm_targets is off")
            return skipped("VM blueprints are not smoke-tested by this version")
        images = (
            ctx.system.run(["incus", "image", "list", "--format", "json"], timeout=60).json() or []
        )
        name = str(blueprint["name"])
        if newest_alias(images, name) is None:
            return failed(f"no image of {name} is published")
        # Only a golden image is launched; images.golden names the others.
        export_root = str(
            ctx.config.get("images", "export_root", default=f"{ctx.config.pinka_root}/images")
        )
        found = golden.review(ctx.system, export_root, images, {name})
        alias = newest_alias(images, name, {a for a, r in found.items() if not r["problems"]})
        if alias is None:
            return failed(f"no image of {name} is golden (see the check images.golden)")
        return smoke_one(ctx, blueprint, alias)

    return run


@dataclass(frozen=True)
class Denial:
    """One kind of AVC denial: whose access was denied on which object.

    Attributes:
        source: The type of the denied subject's SELinux context.
        target: The type of the object's context.
        tclass: The object's class.
        perms: The denied permissions.
        process: The denied process's ``comm`` in a kernel record (``?`` if it
            has none); empty for a userspace record.
        manager: The object manager that checked a userspace record (its
            ``exe``, such as systemd or D-Bus; ``?`` if it has none); empty for
            a kernel record.
    """

    source: str
    target: str
    tclass: str
    perms: str
    process: str = ""
    manager: str = ""

    def __str__(self) -> str:
        """The denial as the detail names it.

        Returns:
            ``comm (source_t) denied { perms } on class (target_t)``, or for a
            userspace record ``source_t denied { perms } on class (target_t) by exe``.
        """
        subject = f"{self.process} ({self.source})" if self.process else self.source
        checked = f" by {self.manager}" if self.manager else ""
        return f"{subject} denied {{ {self.perms} }} on {self.tclass} ({self.target}){checked}"


def _printable(text: str, limit: int = SHOWN_CHARS) -> str:
    """Text a caller may have written, escaped for the operator's terminal and cut."""
    shown = "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)
    return shown if len(shown) <= limit else shown[:limit] + "..."


def _value(match: re.Match[str] | None) -> str:
    return _printable(match.group(1).strip('"'), VALUE_CHARS) if match else "?"


def _last(pattern: re.Pattern[str], body: str) -> re.Match[str] | None:
    found = None
    for found in pattern.finditer(body):  # noqa: B007 - the last one is wanted
        pass
    return found


def _context_type(context: str) -> str:
    parts = context.split(":")
    return parts[2] if len(parts) > 2 else context  # noqa: PLR2004 - user:role:type[:level]


@dataclass(frozen=True)
class AuditRead:
    """What the AVC records of ``ausearch --raw`` output hold.

    Attributes:
        denials: One entry per denial at or after the window's start, in the
            order of the log.
        records: The AVC and USER_AVC records read, at any time.
        unread: Lines that name an AVC denial but are not read as a record.
    """

    denials: list[Denial]
    records: int
    unread: list[str]


def read_records(raw: str, since: float) -> AuditRead:
    """Read the AVC denials of ``ausearch --raw`` output at or after a time.

    Args:
        raw: Raw audit records. The other records of an event (``SYSCALL``,
            ``PROCTITLE``, ...) and granted permissions (``auditallow``) are
            not denials.
        since: Seconds since the epoch; earlier records are left out.

    Returns:
        The denials, the number of records read and the lines not read.
    """
    found = []
    records = 0
    unread = []
    # A record ends at a newline only; splitlines() would also end one at other
    # line breaks (\x1c-\x1e, \x85, \u2028, ...) inside a value.
    for line in raw.split("\n"):
        record = _RECORD.match(line)
        if record is None:
            if _DENIED.search(line):
                unread.append(line)
            continue
        records += 1
        kind, stamp, body = record.groups()
        # In the ENRICHED format auditd adds its interpretation after a \x1d (names
        # from passwd, a group file or a directory): not the record's own fields.
        body = body.split("\x1d", 1)[0]
        denied = _DENIED.search(body)
        if denied is None or float(stamp) < since:
            continue
        contexts = _last(_CONTEXTS, body)
        source, target, tclass = contexts.groups() if contexts else ("?", "?", "?")
        found.append(
            Denial(
                _printable(_context_type(source), VALUE_CHARS),
                _printable(_context_type(target), VALUE_CHARS),
                _printable(tclass, VALUE_CHARS),
                _printable(" ".join(denied.group(1).split()), VALUE_CHARS),
                process=_value(_COMM.search(body)) if kind == "AVC" else "",
                manager=_value(_last(_EXE, body)) if kind == "USER_AVC" else "",
            )
        )
    return AuditRead(found, records, unread)


def _audit_log(system: System, start: dt.datetime, since: str) -> tuple[str, str | None]:
    """The raw AVC records from a time on, or why they cannot be read.

    Args:
        system: Host access.
        start: The window's start, in UTC.
        since: The same, as shown in the detail.

    Returns:
        ``(records, None)``, or ``("", problem)``.
    """
    auditd = system.run(["systemctl", "is-active", "auditd.service"]).stdout.strip()
    if auditd != "active":
        return "", (
            f"auditd is {auditd or 'unknown'}, so the audit log does not hold the denials "
            f"since {since}"
        )
    # -ts takes the date and time in the locale's formats (%x, %X) and the local
    # zone: both are fixed here. It starts at the whole second; read_records()
    # then drops the records of that second before the window's start. --input-logs:
    # without it, ausearch searches its standard input when that is a pipe.
    search = system.run(
        [
            "ausearch",
            "--input-logs",
            "--raw",
            "-m",
            AVC_TYPES,
            "-ts",
            start.strftime("%m/%d/%y"),
            start.strftime("%H:%M:%S"),
        ],
        timeout=120,
        env={"LC_ALL": "C", "TZ": "UTC"},
    )
    return _search_result(search)


def _search_result(search: Result) -> tuple[str, str | None]:
    """The records ausearch printed, or why they cannot be trusted.

    Args:
        search: The result of ``ausearch``.

    Returns:
        ``(records, None)``, or ``("", problem)``.
    """
    if search.returncode in MISSING:
        return "", (
            f"ausearch cannot be run ({_printable(search.stderr.strip()) or search.returncode}), "
            "so the "
            "denials cannot be read; it comes with the package audit (auditd on Debian and Ubuntu)"
        )
    if search.returncode == 0:
        # Exit 0 is a match. Anything on stderr is taken as a problem: a read
        # error can end the search early, still with exit 0.
        if search.stderr.strip():
            return "", f"ausearch reported a problem: {_printable(search.stderr.strip())}"
        if not search.stdout.strip():
            return "", "ausearch reported a match but printed no record"
        return search.stdout, None
    # Exit 1 is also an unreadable log or a bad argument, which say so on stderr;
    # with --raw, "nothing matched" prints nothing ("<no matches>" is taken too).
    if search.returncode == 1 and search.stderr.strip() in NO_MATCHES:
        return "", None
    return "", f"ausearch failed: {_printable(search.stderr.strip()) or search.returncode}"


def _unread(records: str, read: AuditRead) -> str | None:
    """Why ausearch's output cannot be trusted to hold every denial, or None."""
    if records.strip() and not read.records:
        first = _printable(records.strip().split("\n")[0])
        return f"ausearch found records, but none was read as an AVC record: {first}"
    if read.unread:
        return (
            f"{len(read.unread)} of ausearch's lines name an AVC denial but are not read "
            f"as a record, the first: {_printable(read.unread[0])}"
        )
    return None


def check_avc(ctx: Context) -> Outcome:
    """No AVC denial since the first throwaway target was started.

    Args:
        ctx: Check context; the smoke checks record the window's start in its memo.

    Returns:
        The outcome.
    """
    enforce = ctx.system.read_text(SELINUX_ENFORCE)
    if enforce is None:
        return skipped(f"SELinux is not enabled on this host (no {SELINUX_ENFORCE})")
    mode = "enforcing" if enforce.strip() == "1" else "permissive"
    start = ctx.memo.get(WINDOW)
    if not isinstance(start, dt.datetime):
        return skipped("no throwaway target was started, so there is no test window")
    start = start.astimezone(dt.timezone.utc)
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    records, problem = _audit_log(ctx.system, start, since)
    read = read_records(records, start.timestamp())
    problem = problem or _unread(records, read)
    if problem is not None:
        return failed(problem)
    found = read.denials
    if not found:
        return passed(f"no AVC denial since {since} (SELinux {mode})")
    counts: dict[Denial, int] = {}
    for denial in found:
        counts[denial] = counts.get(denial, 0) + 1
    named = [f"{d} x{n}" if n > 1 else str(d) for d, n in list(counts.items())[:SHOWN]]
    if len(counts) > SHOWN:
        named.append(f"{len(counts) - SHOWN} more kinds")
    return failed(
        f"{len(found)} AVC denial{'s' if len(found) > 1 else ''} since {since} "
        f"(SELinux {mode}): " + "; ".join(named)
    )


def smoke_checks(blueprints: list[dict[str, Any]]) -> list[Check]:
    """One smoke check per blueprint, then the AVC check of their window.

    Args:
        blueprints: ``images.blueprints`` of the lab description.

    Returns:
        The checks, in the order of the blueprints, and ``selinux.avc`` last.
    """
    return [
        *(
            Check(
                f"smoke.{b['name']}",
                f"A throwaway {b['name']} target boots, runs its services, reports and is "
                "isolated.",
                "error",
                "Inspect the image (`pinka images list`); check the run ACL and the firewall.",
                _runner(b),
            )
            for b in blueprints
        ),
        Check(
            AVC_CHECK,
            "SELinux logged no AVC denial since the first throwaway target was started.",
            "error",
            "Read the denials since the start the detail names (`sudo env LC_ALL=C TZ=UTC "
            "ausearch -m AVC,USER_AVC -ts <MM/DD/YY> <HH:MM:SS> -i`); relabel the research "
            "space or report the denial. When auditd or ausearch is the problem, see "
            "selinux.avc in How to fix a failed doctor check. Never set SELinux to permissive.",
            check_avc,
        ),
    ]
