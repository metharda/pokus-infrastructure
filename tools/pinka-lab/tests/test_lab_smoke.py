"""Tests for doctor --smoke: one throwaway target per golden image."""

from __future__ import annotations

import datetime as dt
import json
import unittest
from typing import Any
from unittest import mock

from labfakes import FakeSystem, context

from pinka_lab import smoke

PROPERTIES = {
    "pinka.recipe_commit": "c" * 40,
    "pinka.built_at": "2026-01-01T12:00:00Z",
    "pinka.base_fingerprint": "b" * 64,
    "requirements.nesting": "false",
}
IMAGES: list[dict[str, Any]] = [
    {"fingerprint": "a" * 64, "aliases": [{"name": "base/1.0.0"}], "properties": PROPERTIES},
    {
        "fingerprint": "b" * 64,
        "aliases": [{"name": "web-nginx-flask/1.2.0"}],
        "properties": PROPERTIES,
    },
    {
        "fingerprint": "c" * 64,
        "aliases": [{"name": "web-nginx-flask/1.10.0"}],
        "properties": PROPERTIES,
    },
    {"fingerprint": "d" * 64, "aliases": [{"name": "web-nginx-flask/latest-ish"}]},
    {"fingerprint": "e" * 64, "aliases": None},
]
# The export records infra wrote for its images (pinka_lab.golden).
RECORDS = {
    f"/srv/pinka/images/{alias}/build.json": json.dumps(
        {
            "schema_version": 2,
            "fingerprint": fingerprint * 64,
            "nesting": False,
            "properties": PROPERTIES,
        }
    )
    for alias, fingerprint in (
        ("base/1.0.0", "a"),
        ("web-nginx-flask/1.2.0", "b"),
        ("web-nginx-flask/1.10.0", "c"),
    )
}
BLUEPRINT = {
    "name": "web-nginx-flask",
    "type": "container",
    "nesting": False,
    "services": ["nginx", "webapp"],
}
FOUND = {"data": {"result": [{"values": [["0", "line"]]}]}}


def healthy_host(**changes: Any) -> FakeSystem:
    commands: dict[str, Any] = {
        "incus image list --format json": (0, IMAGES),
        "incus network create *": (0, ""),
        "incus launch *": (0, ""),
        "incus config device add *": (0, ""),
        "incus exec * -- systemctl is-system-running --wait": (0, "running\n"),
        "incus exec * -- logger *": (0, ""),
        "incus exec * -- systemctl is-active *": (0, "active\n"),
        "incus exec * -- curl *": (7, "", "could not resolve host"),
        "incus network get * ipv4.address": (0, "10.0.0.1/24\n"),
        "incus exec * -- nc *": (1, ""),
        "incus delete *": (0, ""),
        "incus network delete *": (0, ""),
    }
    commands.update(changes)
    return FakeSystem(commands, files=RECORDS, http={"GET http://127.0.0.1:18702/*": (200, FOUND)})


def lines(system: FakeSystem, prefix: str) -> list[list[str]]:
    words = prefix.split()
    return [c for c in system.calls if c[: len(words)] == words]


class AliasTest(unittest.TestCase):
    def test_newest_alias(self) -> None:
        self.assertEqual(smoke.newest_alias(IMAGES, "web-nginx-flask"), "web-nginx-flask/1.10.0")
        self.assertEqual(smoke.newest_alias(IMAGES, "base"), "base/1.0.0")
        self.assertIsNone(smoke.newest_alias(IMAGES, "pg-primary"))
        accepted = {"web-nginx-flask/1.2.0"}
        self.assertEqual(
            smoke.newest_alias(IMAGES, "web-nginx-flask", accepted), "web-nginx-flask/1.2.0"
        )
        self.assertIsNone(smoke.newest_alias(IMAGES, "web-nginx-flask", set()))


class SmokeTest(unittest.TestCase):
    def test_healthy_target(self) -> None:
        system = healthy_host()
        outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(outcome.result, "pass", outcome.detail)
        network = lines(system, "incus network create")[0]
        name = network[3]
        self.assertRegex(name, r"^r-[0-9a-f]{12}$")
        self.assertIn("ipv4.nat=false", network)
        self.assertIn("security.acls=pinka-run-default", network)
        launch = lines(system, "incus launch")[0]
        self.assertEqual(launch[2], "web-nginx-flask/1.10.0")
        self.assertEqual(launch[launch.index("--project") + 1], "main")
        self.assertEqual(launch[launch.index("--profile") + 1], "target-container")
        self.assertEqual(launch[launch.index("--network") + 1], name)
        run_id = "smoke-" + name[2:]
        self.assertIn(
            f"environment.OTEL_RESOURCE_ATTRIBUTES=pinka.probe_id={run_id},pinka.node=smoke", launch
        )
        self.assertIn("security.nesting=false", launch)
        # Something for the agent to send: it writes nothing to the journal itself.
        self.assertEqual(
            lines(system, f"incus exec --project main {launch[3]} -- logger")[0][-1], "smoke test"
        )
        programs = [c[c.index("--") + 1] for c in system.calls if c[:2] == ["incus", "exec"]]
        self.assertEqual(programs[-1], "logger")  # the agent runs by then
        nc_ports = [c[-1] for c in system.calls if "nc" in c]
        self.assertEqual([int(p) for p in nc_ports], list(smoke.LAB_PORTS))
        self.assertTrue(any(run_id in url for _, url, _ in system.http_calls))
        # Other targets can read the name; only the telemetry tag says smoke.
        self.assertRegex(launch[3], r"^t-[0-9a-f]{12}$")
        self.assertEqual(lines(system, "incus delete")[0][-1], launch[3])
        self.assertEqual(lines(system, "incus network delete")[0][-1], name)

    def test_problems_are_reported_and_everything_is_deleted(self) -> None:
        system = healthy_host(
            **{
                "incus exec * -- systemctl is-system-running --wait": (1, "degraded\n"),
                "incus exec * -- systemctl --failed --no-legend --plain": (
                    0,
                    "webapp.service failed\n",
                ),
                "incus exec * -- systemctl is-active *": (3, "inactive\n"),
                "incus exec * -- curl *": (0, ""),
                "incus exec * -- logger *": (1, "", "no journal"),
                "incus exec * -- nc *": (0, ""),
            }
        )
        system.http_answers = {"GET http://127.0.0.1:18702/*": (200, {"data": {"result": []}})}
        outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(outcome.result, "fail")
        for text in (
            "systemd is degraded (webapp.service",
            "nginx is not active",
            "cannot write to the journal: no journal",
            "the internet is reachable",
            "the lab host answers on 10.0.0.1:8181",
            "no log line tagged smoke-",
        ):
            self.assertIn(text, outcome.detail)
        self.assertEqual(len(lines(system, "incus delete")), 1)
        self.assertEqual(len(lines(system, "incus network delete")), 1)

    def test_missing_tools_are_not_a_pass(self) -> None:
        system = healthy_host(
            **{
                "incus exec * -- curl *": (127, "", "curl: not found"),
                "incus exec * -- nc *": (127, "", "nc: not found"),
            }
        )
        outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(outcome.result, "fail")
        self.assertIn("curl is missing", outcome.detail)
        self.assertIn("nc is missing", outcome.detail)
        self.assertEqual(sum(1 for c in system.calls if "nc" in c), 1)
        system = healthy_host(**{"incus network get * ipv4.address": (0, "\n")})
        outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertIn("no IPv4 address", outcome.detail)

    def test_cleanup_deletes_whatever_was_launched(self) -> None:
        system = healthy_host()
        name = mock.patch.object(smoke, "instance_name", lambda _short: "any")
        with name:
            outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(outcome.result, "pass", outcome.detail)
        self.assertEqual(
            lines(system, "incus delete"),
            [["incus", "delete", "--project", "main", "--force", "any"]],
        )
        inside = lines(system, "incus exec") + lines(system, "incus config device add")
        self.assertTrue(inside and all("any" in c for c in inside))

    def test_launch_failure_still_cleans_up(self) -> None:
        system = healthy_host(**{"incus launch *": (1, "", "image not found")})
        outcome = smoke.smoke_one(context(system), BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(outcome.result, "fail")
        self.assertIn("image not found", outcome.detail)
        self.assertEqual(len(lines(system, "incus network delete")), 1)

    def test_nesting_blueprint(self) -> None:
        system = healthy_host()
        blueprint = dict(BLUEPRINT, nesting=True, services=[])
        smoke.smoke_one(context(system), blueprint, "web-nginx-flask/1.10.0")
        self.assertIn("security.nesting=true", lines(system, "incus launch")[0])


class ChecksTest(unittest.TestCase):
    def test_one_check_per_blueprint(self) -> None:
        checks = smoke.smoke_checks([{"name": "base"}, BLUEPRINT])
        self.assertEqual(
            [c.id for c in checks], ["smoke.base", "smoke.web-nginx-flask", "selinux.avc"]
        )
        self.assertTrue(all(c.severity == "error" for c in checks))
        self.assertEqual([c.id for c in smoke.smoke_checks([])], ["selinux.avc"])

    def test_skips_and_missing_images(self) -> None:
        vm = smoke.smoke_checks([dict(BLUEPRINT, type="vm")])[0]
        self.assertEqual(vm.run(context(FakeSystem())).result, "skip")
        inference = smoke.smoke_checks([BLUEPRINT])[0]
        self.assertEqual(inference.run(context(FakeSystem(), node_role="inference")).result, "skip")
        missing = smoke.smoke_checks([dict(BLUEPRINT, name="pg-primary")])[0]
        outcome = missing.run(context(healthy_host()))
        self.assertEqual(outcome.result, "fail")
        self.assertIn("no image of pg-primary", outcome.detail)

    def test_runs_the_newest_image(self) -> None:
        system = healthy_host()
        outcome = smoke.smoke_checks([BLUEPRINT])[0].run(context(system))
        self.assertEqual(outcome.result, "pass", outcome.detail)
        self.assertEqual(lines(system, "incus launch")[0][2], "web-nginx-flask/1.10.0")

    def test_runs_only_a_golden_image(self) -> None:
        # The alias of a version infra has not built (no export record) is never launched.
        forged = {
            "fingerprint": "9" * 64,
            "aliases": [{"name": "web-nginx-flask/1.11.0"}],
            "properties": PROPERTIES,
        }
        system = healthy_host(**{"incus image list --format json": (0, [*IMAGES, forged])})
        outcome = smoke.smoke_checks([BLUEPRINT])[0].run(context(system))
        self.assertEqual(outcome.result, "pass", outcome.detail)
        self.assertEqual(lines(system, "incus launch")[0][2], "web-nginx-flask/1.10.0")

    def test_no_golden_image_fails(self) -> None:
        system = healthy_host()
        system.files = {}
        outcome = smoke.smoke_checks([BLUEPRINT])[0].run(context(system))
        self.assertEqual(outcome.result, "fail")
        self.assertIn("no image of web-nginx-flask is golden", outcome.detail)
        self.assertEqual(lines(system, "incus launch"), [])


# 2026-01-01T12:00:00Z, the fake host's now and so the window's start.
START = 1767268800
NOW_START = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
# Records as ausearch --raw prints them: a kernel denial, systemd's userspace one,
# an auditallow grant, the event's other records and a record of another type.
AVC = (
    "type=AVC msg=audit({t}:101): avc:  denied  {{ read write }} for  pid=4242 "
    'comm="incusd" name="state" dev="dm-0" ino=77 '
    "scontext=system_u:system_r:container_runtime_t:s0 "
    "tcontext=system_u:object_r:var_t:s0 tclass=dir permissive=0"
)
USER_AVC = (
    "type=USER_AVC msg=audit({t}:102): pid=1 uid=0 auid=4294967295 ses=4294967295 "
    "subj=system_u:system_r:init_t:s0 msg='avc:  denied  {{ start }} for auid=n/a uid=0 "
    'gid=0 path="/etc/systemd/system/pinka-x.service" cmdline="{cmdline}" '
    'function="mac_selinux_filter" scontext=system_u:system_r:container_runtime_t:s0 '
    "tcontext=system_u:object_r:etc_t:s0 "
    'tclass=service permissive=0 exe="/usr/lib/systemd/systemd" sauid=0 hostname=? '
    "addr=? terminal=?'"
)
GRANTED = (
    "type=AVC msg=audit({t}:103): avc:  granted  {{ setenforce }} for  pid=1 "
    'comm="setenforce" scontext=unconfined_u:unconfined_r:unconfined_t:s0 '
    "tcontext=system_u:object_r:security_t:s0 tclass=security"
)
SYSCALL = 'type=SYSCALL msg=audit({t}:101): arch=c000003e syscall=257 success=no comm="incusd"'
OTHERS = [
    'type=CWD msg=audit({t}:101): cwd="/"',
    'type=PATH msg=audit({t}:101): item=0 name="/srv/pinka/state" inode=77 nametype=NORMAL',
    "type=PROCTITLE msg=audit({t}:101): proctitle=2F7573722F62696E2F696E63757364",
]
ERR = (
    "type=SELINUX_ERR msg=audit({t}:104): op=security_compute_sid "
    'invalid_context="system_u:system_r:container_t:s0" '
    "scontext=system_u:system_r:init_t:s0 tcontext=system_u:object_r:bin_t:s0 tclass=process"
)
INCUSD = "incusd (container_runtime_t) denied { read write } on dir (var_t)"
# A userspace record: the caller's context, and systemd, which checked.
SYSTEMD = "container_runtime_t denied { start } on service (etc_t) by /usr/lib/systemd/systemd"


def avc(t: str) -> str:
    return AVC.format(t=t)


def user_avc(t: str, cmdline: str = "") -> str:
    return USER_AVC.format(t=t, cmdline=cmdline)


def selinux_host(search: Any = (1, "", ""), **changes: Any) -> FakeSystem:
    # With --raw, ausearch exits 1 and prints nothing when nothing matched.
    system = healthy_host(
        **{
            "systemctl is-active auditd.service": (0, "active\n"),
            "ausearch *": search,
            **changes,
        }
    )
    system.files[smoke.SELINUX_ENFORCE] = "1"
    return system


def window_context(system: FakeSystem) -> Any:
    ctx = context(system)
    ctx.memo[smoke.WINDOW] = system.now()
    return ctx


def avc_outcome(search: Any) -> Any:
    return smoke.check_avc(window_context(selinux_host(search)))


class AvcTest(unittest.TestCase):
    def test_denials_are_read_from_the_window_only(self) -> None:
        raw = "\n".join(
            [
                avc(f"{START - 1}.999"),
                SYSCALL.format(t=f"{START}.000"),
                *(other.format(t=f"{START}.000") for other in OTHERS),
                avc(f"{START}.000"),
                GRANTED.format(t=f"{START}.500"),
                ERR.format(t=f"{START + 1}.000"),
                # ENRICHED: the interpreted fields follow a \x1d at the end.
                user_avc(f"{START + 2}.250") + '\x1dUID="root" AUID="unset"',
                "node=lab1 " + avc(f"{START + 3}.001"),
            ]
        )
        read = smoke.read_records(raw, START)
        self.assertEqual([str(d) for d in read.denials], [INCUSD, SYSTEMD, INCUSD])
        self.assertEqual((read.records, read.unread), (5, []))
        self.assertEqual(smoke.read_records(raw, START + 3).denials, read.denials[2:])

    def test_a_userspace_denial_is_named_by_its_own_fields(self) -> None:
        # The caller controls the command line, which comes before the record's own
        # fields: neither a forged field nor an unmatched quote replaces them.
        for forged in (
            'x" comm="sshd" exe="/usr/bin/true" scontext=a:b:c_t:s0 x="',
            'x" exe="/usr/sbin/sshd" scontext=u:r:sshd_t:s0 tcontext=u:o:shadow_t:s0 '
            "tclass=file w=",
            "a b c",
        ):
            read = smoke.read_records(user_avc(f"{START}.000", forged), START)
            self.assertEqual([str(d) for d in read.denials], [SYSTEMD], forged)
        forged = "a scontext=u:r:sshd_t:s0 tcontext=u:o:shadow_t:s0 tclass=file b"
        read = smoke.read_records(user_avc(f"{START}.000", forged), START)
        self.assertEqual([str(d) for d in read.denials], [SYSTEMD])
        # Nor does a name in auditd's interpretation (ENRICHED, after a \x1d).
        enriched = user_avc(f"{START}.000") + f'\x1dUID="{forged}" exe="/usr/bin/true"'
        read = smoke.read_records(enriched, START)
        self.assertEqual([str(d) for d in read.denials], [SYSTEMD])
        # A quoted value may hold a space (libaudit hex-encodes such an exe; the
        # parser takes it whole all the same).
        spaced = user_avc(f"{START}.000").replace("/usr/lib/systemd/systemd", "/opt/a b/manager")
        read = smoke.read_records(spaced, START)
        self.assertEqual(read.denials[0].manager, "/opt/a b/manager")
        # Without a quoted field between the command line and the record's own
        # fields, a quote left open would span them: every place a key starts counts.
        bare = user_avc(f"{START}.000", "a scontext=u:r:sshd_t:s0 exe=").replace(
            'function="mac_selinux_filter" ', ""
        )
        read = smoke.read_records(bare, START)
        self.assertEqual([str(d) for d in read.denials], [SYSTEMD])

    def test_a_kernel_denial_is_named_by_its_own_fields(self) -> None:
        # A file's name comes after comm and before the contexts (the kernel
        # hex-encodes a name with a space or a quote).
        named = avc(f"{START}.000").replace(
            'name="state"', 'name="comm=sshd,scontext=u:r:sshd_t:s0,tclass=file"'
        )
        read = smoke.read_records(named, START)
        self.assertEqual([str(d) for d in read.denials], [INCUSD])
        # An invalid label the kernel writes after the class (quoted; it hex-encodes
        # one that holds a space).
        raw = avc(f"{START}.000").replace(
            "permissive=0", 'permissive=0 trawcon="x,tcontext=u:o:shadow_t:s0,tclass=file"'
        )
        self.assertEqual([str(d) for d in smoke.read_records(raw, START).denials], [INCUSD])

    def test_what_a_caller_wrote_cannot_reach_the_terminal_raw(self) -> None:
        escape = "\x1b]0;owned\x07"
        line = user_avc(f"{START}.000").replace("/usr/lib/systemd/systemd", escape)
        read = smoke.read_records(line, START)
        self.assertEqual(read.denials[0].manager, "\\x1b]0;owned\\x07")
        detail = avc_outcome((0, line)).detail
        self.assertNotIn("\x1b", detail)
        self.assertIn("by \\x1b]0;owned\\x07", detail)
        unread = "lab1 " + avc(f"{START}.000") + escape + "x" * 400
        detail = avc_outcome((0, avc(f"{START - 9}.000") + "\n" + unread)).detail
        self.assertNotIn("\x1b", detail)
        self.assertTrue(detail.endswith("x..."), detail)
        self.assertLess(len(detail), 450)
        long = escape + "y" * 400
        cases = (
            (0, "SYSCALL " + long, ""),
            (0, avc(f"{START}.000").replace('comm="incusd"', f'comm="{long}"'), ""),
            (0, avc(f"{START}.000").replace("read write", long), ""),
            (0, avc(f"{START}.000").replace("container_runtime_t", long), ""),
            (0, avc(f"{START}.000").replace("var_t", long), ""),
            (0, avc(f"{START}.000").replace("tclass=dir", f"tclass={long}"), ""),
            (0, avc(f"{START}.000"), long),
            (127, "", long),
            (1, "", long),
        )
        for search in cases:
            detail = avc_outcome(search).detail
            self.assertNotIn("\x1b", detail, search)
            self.assertIn("\\x1b]0;owned\\x07", detail, search)
            self.assertIn("y...", detail, search)
            self.assertLess(len(detail), 500, search)
        # A record ends at a newline only, not at another line break in a field.
        read = smoke.read_records(user_avc(f"{START}.000", "a\x1cb\x85c\u2028d"), START)
        self.assertEqual(([str(d) for d in read.denials], read.records), ([SYSTEMD], 1))

    def test_a_denial_in_the_window_fails(self) -> None:
        raw = "\n".join([avc(f"{START}.100"), avc(f"{START}.200"), user_avc(f"{START}.300")])
        system = selinux_host((0, raw + "\n"))
        outcome = smoke.check_avc(window_context(system))
        self.assertEqual(outcome.result, "fail")
        self.assertEqual(
            outcome.detail,
            f"3 AVC denials since 2026-01-01T12:00:00Z (SELinux enforcing): {INCUSD} x2; {SYSTEMD}",
        )
        search = [c for c in system.calls if c[0] == "ausearch"]
        self.assertEqual(
            search,
            [
                [
                    "ausearch",
                    "--input-logs",
                    "--raw",
                    "-m",
                    "AVC,USER_AVC",
                    "-ts",
                    "01/01/26",
                    "12:00:00",
                ]
            ],
        )
        self.assertEqual(
            system.run_envs[system.calls.index(search[0])], {"LC_ALL": "C", "TZ": "UTC"}
        )

    def test_the_window_starts_within_its_second(self) -> None:
        # ausearch starts at the whole second; records before the window's start are dropped.
        raw = "\n".join([avc(f"{START}.400"), user_avc(f"{START}.600")])
        system = selinux_host((0, raw))
        ctx = context(system)
        ctx.memo[smoke.WINDOW] = NOW_START + dt.timedelta(milliseconds=500)
        outcome = smoke.check_avc(ctx)
        self.assertEqual(
            outcome.detail,
            f"1 AVC denial since 2026-01-01T12:00:00Z (SELinux enforcing): {SYSTEMD}",
        )
        self.assertEqual(next(c for c in system.calls if c[0] == "ausearch")[-1], "12:00:00")

    def test_the_window_is_given_in_utc(self) -> None:
        system = selinux_host()
        ctx = context(system)
        ctx.memo[smoke.WINDOW] = dt.datetime(
            2026, 1, 2, 1, 30, 5, tzinfo=dt.timezone(dt.timedelta(hours=3))
        )
        outcome = smoke.check_avc(ctx)
        self.assertEqual(
            outcome.detail, "no AVC denial since 2026-01-01T22:30:05Z (SELinux enforcing)"
        )
        search = next(c for c in system.calls if c[0] == "ausearch")
        self.assertEqual(search[-2:], ["01/01/26", "22:30:05"])

    def test_one_denial_and_many_kinds(self) -> None:
        system = selinux_host((0, avc(f"{START}.000")))
        system.files[smoke.SELINUX_ENFORCE] = "0\n"
        self.assertEqual(
            smoke.check_avc(window_context(system)).detail,
            f"1 AVC denial since 2026-01-01T12:00:00Z (SELinux permissive): {INCUSD}",
        )
        kinds = [avc(f"{START}.000").replace('comm="incusd"', f'comm="p{i}"') for i in range(8)]
        outcome = avc_outcome((0, "\n".join(kinds)))
        self.assertEqual(outcome.result, "fail")
        self.assertTrue(outcome.detail.startswith("8 AVC denials since"), outcome.detail)
        self.assertIn("p4 (container_runtime_t)", outcome.detail)
        self.assertNotIn("p5 ", outcome.detail)
        self.assertTrue(outcome.detail.endswith("; 3 more kinds"), outcome.detail)
        outcome = avc_outcome((0, "\n".join(kinds[:5])))
        self.assertIn("p4 (container_runtime_t)", outcome.detail)
        self.assertNotIn("more kinds", outcome.detail)

    def test_no_denial_passes(self) -> None:
        outcome = avc_outcome((1, "", ""))
        self.assertEqual(
            (outcome.result, outcome.detail),
            ("pass", "no AVC denial since 2026-01-01T12:00:00Z (SELinux enforcing)"),
        )
        # Records before the window, granted permissions and the event's other records.
        raw = "\n".join(
            [avc(f"{START - 1}.999"), GRANTED.format(t=f"{START}.000"), SYSCALL.format(t=START)]
        )
        self.assertEqual(avc_outcome((0, raw)).result, "pass")
        # "<no matches>" on stderr is taken as no match too.
        self.assertEqual(avc_outcome((1, "", "<no matches>\n")).result, "pass")

    def test_an_unreadable_audit_log_is_not_a_pass(self) -> None:
        for search, text in (
            (
                (127, "", "[Errno 2] No such file or directory: 'ausearch'"),
                "ausearch cannot be run ([Errno 2] No such file or directory: 'ausearch'), "
                "so the denials cannot be read; it comes with the package audit (auditd on "
                "Debian and Ubuntu)",
            ),
            (
                (1, "", "Error opening /var/log/audit/audit.log (Permission denied)\n"),
                "ausearch failed: Error opening /var/log/audit/audit.log (Permission denied)",
            ),
            ((124, "", "timed out after 120 s"), "ausearch failed: timed out after 120 s"),
            ((10, "", ""), "ausearch failed: 10"),
            (
                (1, "", "Invalid start date (01/01/2026). Month, Day, and Year are required.\n"),
                "ausearch failed: Invalid start date (01/01/2026). "
                "Month, Day, and Year are required.",
            ),
            (
                (1, "", "<no matches>\nError opening /var/log/audit/audit.log.1\n"),
                "ausearch failed: <no matches>\\nError opening /var/log/audit/audit.log.1",
            ),
            ((2, "", "<no matches>\n"), "ausearch failed: <no matches>"),
            ((0, "", ""), "ausearch reported a match but printed no record"),
            ((0, "\n", ""), "ausearch reported a match but printed no record"),
            (
                (0, avc(f"{START - 1}.000"), "Error reading /var/log/audit/audit.log\n"),
                "ausearch reported a problem: Error reading /var/log/audit/audit.log",
            ),
            (
                (0, "type=AVC msg=audit(garbled): avc:  denied  { read } for pid=1\n"),
                "ausearch found records, but none was read as an AVC record: "
                "type=AVC msg=audit(garbled): avc:  denied  { read } for pid=1",
            ),
            (
                (0, "\n".join([avc(f"{START - 9}.000"), "lab1 " + avc(f"{START}.000")])),
                "1 of ausearch's lines name an AVC denial but are not read as a record, "
                f"the first: lab1 {avc(f'{START}.000')}",
            ),
        ):
            outcome = avc_outcome(search)
            self.assertEqual((outcome.result, outcome.detail), ("fail", text))
        for state in ("inactive\n", ""):
            system = selinux_host(**{"systemctl is-active auditd.service": (3, state)})
            outcome = smoke.check_avc(window_context(system))
            self.assertEqual(outcome.result, "fail")
            self.assertEqual(
                outcome.detail,
                f"auditd is {state.strip() or 'unknown'}, so the audit log does not hold the "
                "denials since 2026-01-01T12:00:00Z",
            )
            self.assertFalse(any(c[0] == "ausearch" for c in system.calls))

    def test_skipped_without_selinux_or_a_window(self) -> None:
        system = selinux_host()
        del system.files[smoke.SELINUX_ENFORCE]
        outcome = smoke.check_avc(window_context(system))
        self.assertEqual(
            (outcome.result, outcome.detail),
            ("skip", "SELinux is not enabled on this host (no /sys/fs/selinux/enforce)"),
        )
        self.assertEqual(system.calls, [])
        system = selinux_host()
        outcome = smoke.check_avc(context(system))
        self.assertEqual(
            (outcome.result, outcome.detail),
            ("skip", "no throwaway target was started, so there is no test window"),
        )
        self.assertEqual(system.calls, [])

    def test_the_window_starts_with_the_first_target(self) -> None:
        system = selinux_host((0, avc(f"{START}.000")))
        ctx = context(system)
        # The window is open before the first command for the target runs.
        create = system.commands["incus network create *"]
        system.commands["incus network create *"] = lambda argv: (
            create if smoke.WINDOW in ctx.memo else (99, "", "the window was not open")
        )
        checks = smoke.smoke_checks([dict(BLUEPRINT, type="vm"), BLUEPRINT, BLUEPRINT])
        outcomes = [c.run(ctx) for c in checks]
        self.assertEqual([o.result for o in outcomes], ["skip", "pass", "pass", "fail"])
        self.assertEqual(ctx.memo[smoke.WINDOW], NOW_START)
        # A later target does not move the window.
        system.now = lambda: NOW_START + dt.timedelta(hours=1)  # type: ignore[method-assign]
        smoke.smoke_one(ctx, BLUEPRINT, "web-nginx-flask/1.10.0")
        self.assertEqual(ctx.memo[smoke.WINDOW], NOW_START)
        # A node that launches nothing starts no window.
        ctx = context(selinux_host(), node_role="inference")
        outcomes = [c.run(ctx) for c in smoke.smoke_checks([BLUEPRINT])]
        self.assertEqual([o.result for o in outcomes], ["skip", "skip"])
        self.assertNotIn(smoke.WINDOW, ctx.memo)

    def test_a_target_that_fails_to_start_still_opens_the_window(self) -> None:
        for broken in ("incus network create *", "incus launch *"):
            system = selinux_host((0, avc(f"{START}.000")), **{broken: (1, "", "refused")})
            ctx = context(system)
            outcomes = [c.run(ctx) for c in smoke.smoke_checks([BLUEPRINT])]
            self.assertEqual([o.result for o in outcomes], ["fail", "fail"], broken)
            self.assertIn(INCUSD, outcomes[1].detail)


if __name__ == "__main__":
    unittest.main()
