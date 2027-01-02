"""Unit tests for the detectors."""

from __future__ import annotations

import ipaddress
import json
import os
import unittest
from unittest import mock

from helpers import Recorder, TempRootCase, runner

from pinka_preflight.detect import (
    conflicts,
    environment,
    gpu,
    hardware,
    kernel,
    lab,
    os_release,
    timesync,
)
from pinka_preflight.fs import FileSystem
from pinka_preflight.runner import FixtureRunner


class OsReleaseTest(TempRootCase):
    def test_parse_quotes_and_comments(self) -> None:
        raw = os_release.parse_os_release(
            '# comment\nNAME="Example Linux"\nID=example\nID_LIKE="debian ubuntu"\n'
            'VERSION_ID=\'13\'\nPRETTY_NAME="With \\"quote\\""\nbroken line\nlower=x\n'
        )
        self.assertEqual(raw["NAME"], "Example Linux")
        self.assertEqual(raw["ID"], "example")
        self.assertEqual(raw["VERSION_ID"], "13")
        self.assertEqual(raw["PRETTY_NAME"], 'With "quote"')
        self.assertNotIn("lower", raw)

    def test_detect_with_fallback_path(self) -> None:
        self.put("/usr/lib/os-release", 'ID="Fedora"\nVERSION_ID=44\nID_LIKE=""\n')
        osr = os_release.detect_os_release(self.fs())
        assert osr is not None
        self.assertEqual(osr.id, "fedora")
        self.assertEqual(osr.id_like, [])
        self.assertEqual(osr.version_major, "44")

    def test_missing_os_release(self) -> None:
        self.assertIsNone(os_release.detect_os_release(self.fs()))

    def test_defaults(self) -> None:
        self.put("/etc/os-release", "NAME=x\n")
        osr = os_release.detect_os_release(self.fs())
        assert osr is not None
        self.assertEqual(osr.id, "linux")
        self.assertIsNone(osr.version_major)


def signals(**overrides: environment.SignalValue) -> dict[str, environment.SignalValue]:
    base: dict[str, environment.SignalValue] = {
        "osrelease": "6.8.0-85-generic",
        "osrelease_microsoft": False,
        "osrelease_wsl2": False,
        "wsl1_kernel": False,
        "dev_dxg": False,
        "usr_lib_wsl": False,
        "wsl_interop": None,
        "wsl_conf": False,
        "systemd_detect_virt": "none",
        "systemd_detect_virt_vm": "none",
        "systemd_detect_virt_container": "none",
        "cpu_hypervisor_flag": False,
        "dmi_sys_vendor": "Example Board Vendor",
        "dmi_product_name": "Desktop",
        "dmi_board_vendor": None,
        "dmi_bios_vendor": None,
        "dockerenv": False,
        "containerenv": False,
        "pid1_container_env": None,
        "cgroup_container_hint": None,
    }
    base.update(overrides)
    return base


class EnvironmentTest(TempRootCase):
    def test_baremetal_high_confidence(self) -> None:
        env = environment.classify(signals())
        self.assertEqual((env.env_class, env.confidence), ("baremetal", "high"))

    def test_wsl_is_never_a_container(self) -> None:
        env = environment.classify(
            signals(
                systemd_detect_virt="wsl",
                systemd_detect_virt_container="wsl",
                osrelease_microsoft=True,
                osrelease="6.6.87.2-microsoft-standard-WSL2",
                osrelease_wsl2=True,
                usr_lib_wsl=True,
            )
        )
        self.assertEqual(env.env_class, "wsl2")
        self.assertEqual(env.hypervisor, "microsoft")

    def test_wsl_reported_without_microsoft_kernel_is_a_conflict(self) -> None:
        env = environment.classify(
            signals(systemd_detect_virt="wsl", systemd_detect_virt_container="wsl")
        )
        self.assertEqual(env.env_class, "wsl2")
        self.assertEqual(env.confidence, "low")
        self.assertTrue(env.conflicts_between_signals)

    def test_wsl1_kernel(self) -> None:
        env = environment.classify(
            signals(
                osrelease="4.4.0-19041-Microsoft",
                osrelease_microsoft=True,
                wsl1_kernel=True,
                systemd_detect_virt=None,
            )
        )
        self.assertEqual(env.env_class, "wsl1")

    def test_container_markers(self) -> None:
        for marker in (
            {"dockerenv": True},
            {"containerenv": True},
            {"pid1_container_env": "podman"},
            {"systemd_detect_virt_container": "lxc"},
            {"cgroup_container_hint": "kubepods"},
        ):
            self.assertEqual(environment.classify(signals(**marker)).env_class, "container", marker)

    def test_vm_with_matching_dmi(self) -> None:
        env = environment.classify(
            signals(systemd_detect_virt_vm="kvm", cpu_hypervisor_flag=True, dmi_sys_vendor="QEMU")
        )
        self.assertEqual((env.env_class, env.hypervisor, env.confidence), ("vm", "kvm", "high"))

    def test_vm_with_conflicting_dmi(self) -> None:
        env = environment.classify(
            signals(
                systemd_detect_virt_vm="vmware", cpu_hypervisor_flag=True, dmi_sys_vendor="QEMU"
            )
        )
        self.assertEqual(env.env_class, "vm")
        self.assertTrue(env.conflicts_between_signals)

    def test_unknown_hypervisor_name(self) -> None:
        self.assertEqual(
            environment.classify(signals(systemd_detect_virt_vm="bhyve")).hypervisor, "other"
        )

    def test_sdv_none_but_one_vm_signal(self) -> None:
        env = environment.classify(signals(cpu_hypervisor_flag=True))
        self.assertEqual((env.env_class, env.confidence), ("baremetal", "low"))

    def test_without_systemd_detect_virt(self) -> None:
        none = {
            "systemd_detect_virt": None,
            "systemd_detect_virt_vm": None,
            "systemd_detect_virt_container": None,
        }
        self.assertEqual(environment.classify(signals(**none)).confidence, "medium")
        self.assertEqual(
            environment.classify(
                signals(**none, cpu_hypervisor_flag=True, dmi_sys_vendor="VMware, Inc.")
            ).env_class,
            "vm",
        )
        self.assertEqual(
            environment.classify(signals(**none, cpu_hypervisor_flag=True)).hypervisor, "other"
        )
        self.assertEqual(
            environment.classify(signals(**none, dmi_sys_vendor=None)).env_class, "unknown"
        )

    def test_microsoft_hardware_is_not_a_vm(self) -> None:
        self.assertIsNone(
            environment.dmi_hypervisor(
                signals(dmi_sys_vendor="Microsoft Corporation", dmi_product_name="Surface Laptop")
            )
        )
        self.assertEqual(
            environment.dmi_hypervisor(
                signals(dmi_sys_vendor="Microsoft Corporation", dmi_product_name="Virtual Machine")
            ),
            "microsoft",
        )

    def test_wsl_conf_defaults_and_values(self) -> None:
        defaults = environment.parse_wsl_conf(None)
        self.assertFalse(defaults.present)
        self.assertFalse(defaults.systemd)
        self.assertTrue(defaults.automount)
        conf = environment.parse_wsl_conf(
            "[boot]\nsystemd=true\n[interop]\nenabled=false\n[network]\nhostname=pinka-lab\n"
        )
        self.assertTrue(conf.systemd)
        self.assertFalse(conf.interop_enabled)
        self.assertEqual(conf.hostname, "pinka-lab")
        conf.interop_registered = "enabled"
        self.assertTrue(conf.interop_enabled)
        self.assertFalse(environment.parse_wsl_conf("not an ini [").systemd)

    def test_detect_collects_signals_from_fs(self) -> None:
        self.put("/proc/sys/kernel/osrelease", "6.6.87.2-microsoft-standard-WSL2\n")
        self.put("/proc/sys/fs/binfmt_misc/WSLInterop", "disabled\n")
        self.put("/proc/1/environ", b"container=podman\0HOME=/\0")
        self.put("/etc/wsl.conf", "[boot]\nsystemd=true\n")
        env = environment.detect_environment(self.fs(), runner({"systemd-detect-virt": "wsl\n"}))
        self.assertEqual(env.env_class, "wsl2")
        self.assertEqual(env.signals["pid1_container_env"], "podman")
        assert env.wsl is not None
        self.assertFalse(env.wsl.interop_enabled)
        self.assertTrue(env.wsl.systemd)


class KernelTest(TempRootCase):
    def test_module_states(self) -> None:
        self.put("/proc/modules", "overlay 1 0 - Live 0x0\n")
        self.mkdir("/sys/module/veth")
        r = runner({"modprobe -n nf_tables": ""})
        fs = self.fs()
        loaded = kernel.loaded_modules(fs)
        self.assertEqual(kernel.module_state(fs, r, "overlay", loaded), "loaded")
        self.assertEqual(kernel.module_state(fs, r, "veth", loaded), "builtin")
        self.assertEqual(kernel.module_state(fs, r, "nf_tables", loaded), "loadable")
        self.assertEqual(kernel.module_state(fs, r, "btrfs", loaded), "missing")

    def test_secure_boot_sources(self) -> None:
        fs = self.fs()
        self.assertEqual(
            kernel.detect_secure_boot(fs, runner({"mokutil --sb-state": "SecureBoot enabled\n"})),
            "enabled",
        )
        self.assertEqual(kernel.detect_secure_boot(fs, runner()), "not_efi")
        self.mkdir("/sys/firmware/efi")
        self.assertEqual(kernel.detect_secure_boot(fs, runner()), "unknown")
        self.put("/sys/firmware/efi/efivars/SecureBoot-test", b"\x06\x00\x00\x00\x00")
        self.assertEqual(kernel.detect_secure_boot(fs, runner()), "disabled")
        self.put("/sys/firmware/efi/efivars/SecureBoot-test", b"\x06\x00\x00\x00\x01")
        self.assertEqual(kernel.detect_secure_boot(fs, runner()), "enabled")

    def test_mac_detection(self) -> None:
        fs = self.fs()
        self.assertEqual(kernel.detect_mac(fs, runner()), ("none", None))
        self.assertEqual(
            kernel.detect_mac(fs, runner({"getenforce": "Permissive\n"})), ("selinux", "permissive")
        )
        self.mkdir("/sys/kernel/security/apparmor")
        self.assertEqual(kernel.detect_mac(fs, runner()), ("apparmor", "enabled"))
        self.put("/sys/module/apparmor/parameters/enabled", "N\n")
        self.assertEqual(kernel.detect_mac(fs, runner()), ("apparmor", "disabled"))
        self.put("/sys/fs/selinux/enforce", "1")
        self.assertEqual(kernel.detect_mac(fs, runner()), ("selinux", "enforcing"))

    def test_cgroup2_requires_controllers_and_fstype(self) -> None:
        self.put("/proc/1/comm", "systemd\n")
        self.put("/sys/fs/cgroup/cgroup.controllers", "cpu memory\n")
        info = kernel.detect_kernel(self.fs(), runner({"stat -f -c %T /sys/fs/cgroup": "tmpfs\n"}))
        self.assertFalse(info.cgroup2)
        self.assertEqual(info.cgroup2_controllers, [])
        info = kernel.detect_kernel(
            self.fs(), runner({"stat -f -c %T /sys/fs/cgroup": "cgroup2fs\n"})
        )
        self.assertTrue(info.cgroup2)
        self.assertEqual(info.cgroup2_controllers, ["cpu", "memory"])
        self.assertTrue(info.systemd_pid1)
        self.assertIsNone(info.system_state)

    def test_feature_present_via_filesystems(self) -> None:
        self.put("/proc/filesystems", "nodev\toverlay\n\tbtrfs\n")
        info = kernel.detect_kernel(self.fs(), runner())
        self.assertTrue(info.feature_present("btrfs"))
        self.assertFalse(info.module_available("btrfs"))
        self.assertFalse(info.feature_present("veth"))


class HardwareTest(TempRootCase):
    def test_parsers(self) -> None:
        mem = hardware.parse_meminfo("MemTotal: 2097152 kB\nHugePages_Total: 0\nbad\n")
        self.assertEqual(mem["MemTotal"], 2 * 1024**3)
        self.assertEqual(mem["HugePages_Total"], 0)
        self.assertIsNone(hardware.parse_cpu_max("max 100000"))
        self.assertEqual(hardware.parse_cpu_max("200000 100000"), 2.0)
        self.assertIsNone(hardware.parse_cpu_max("x y"))
        self.assertIsNone(hardware.parse_cpu_max(None))

    def test_nearest_existing_and_disk_info(self) -> None:
        self.mkdir("/srv")
        fs = self.fs()
        self.assertEqual(hardware.nearest_existing(fs, "/srv/pinka/data"), "/srv")
        self.assertEqual(hardware.nearest_existing(fs, "/missing"), "/")
        r = runner(
            {
                "df --output=target,fstype,size,avail -B1 /srv": (
                    "Mounted on Type 1B-blocks Avail\n/srv btrfs 2147483648 1073741824\n"
                ),
                "df --output=target,fstype,size,avail -B1 /": (
                    "Mounted on Type 1B-blocks Avail\n/mnt/a b ext4 2147483648 1073741824\n"
                ),
            }
        )
        d = hardware.disk_info(fs, r, "/srv/pinka")
        self.assertEqual(
            (d.checked_path, d.mount, d.fstype, d.size_gib, d.free_gib),
            ("/srv", "/srv", "btrfs", 2.0, 1.0),
        )
        # A mount point with a space keeps it: df prints it as it is.
        self.assertEqual(hardware.disk_info(fs, r, "/missing").mount, "/mnt/a b")
        self.assertIsNone(hardware.disk_info(fs, runner(), "/srv").free_gib)

    def test_quota_limits_threads_and_block_devices(self) -> None:
        self.put("/sys/fs/cgroup/cpu.max", "400000 100000\n")
        self.put("/sys/block/nvme0n1/size", "2048\n")
        self.put("/sys/block/nvme0n1/queue/rotational", "0\n")
        self.put("/sys/block/nvme0n1/device/model", "Example NVMe\n")
        self.put("/sys/block/loop0/size", "8\n")
        hw = hardware.detect_hardware(self.fs(), runner(cpu_count=24), "/srv/pinka")
        self.assertEqual(hw.cpu_threads_effective, 4)
        self.assertEqual([b.name for b in hw.block_devices], ["nvme0n1"])
        self.assertEqual(hw.block_devices[0].model, "Example NVMe")
        self.assertFalse(hw.block_devices[0].rotational)
        self.assertIsNone(hw.memory_gib)


class GpuTest(TempRootCase):
    def test_parse_nvidia_smi(self) -> None:
        gpus = gpu.parse_nvidia_smi("A, 8188 MiB, 1.0, 8.6\nB, [N/A], 1.0, 7.5\nbroken\n")
        # The memory as reported, in MiB, not rounded.
        self.assertEqual(gpus[0], ("A", 8188.0, "1.0", "8.6"))
        self.assertIsNone(gpus[1][1])
        self.assertEqual(len(gpus), 2)

    def test_parse_driver_cuda(self) -> None:
        version = (
            "NVIDIA-SMI version  : 590.48.01\nNVML version        : 590.48\n"
            "DRIVER version      : 590.48.01\nCUDA Version        : 13.1\n"
        )
        banner = (
            "| NVIDIA-SMI 590.48.01              Driver Version: 590.48.01"
            "      CUDA Version: 13.1     |\n"
        )
        renamed = (
            'CUDA version : Deprecated, see "CUDA UMD version" instead\nCUDA UMD version : 13.3\n'
        )
        self.assertEqual(gpu.parse_driver_cuda(version), "13.1")
        self.assertEqual(gpu.parse_driver_cuda(banner), "13.1")
        self.assertEqual(gpu.parse_driver_cuda(renamed), "13.3")
        self.assertEqual(gpu.parse_driver_cuda("CUDA Version : 13.0.2\n"), "13.0")
        self.assertIsNone(gpu.parse_driver_cuda("CUDA Version : N/A\n"))
        self.assertIsNone(gpu.parse_driver_cuda(""))

    def test_driver_cuda_from_version_or_banner(self) -> None:
        self.put("/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de\n")
        self.put("/sys/bus/pci/devices/0000:01:00.0/class", "0x030000\n")
        self.put("/proc/driver/nvidia/version", "NVRM version: 580.82.07\n")
        query = f"nvidia-smi {' '.join(gpu.QUERY)}"
        row = "GPU, 12282 MiB, 580.82.07, 8.9\n"
        info = gpu.detect_gpu(
            self.fs(),
            runner({query: row, "nvidia-smi --version": "CUDA Version : 13.0\n"}),
            "baremetal",
        )
        self.assertEqual(info.driver_cuda, "13.0")
        banner = "| NVIDIA-SMI 580.82.07   Driver Version: 580.82.07   CUDA Version: 13.0 |\n"
        info = gpu.detect_gpu(
            self.fs(),
            runner({query: row, "nvidia-smi --version": ("", 2), "nvidia-smi": banner}),
            "baremetal",
        )
        self.assertEqual(info.driver_cuda, "13.0")
        info = gpu.detect_gpu(self.fs(), runner({query: row}), "baremetal")
        self.assertIsNone(info.driver_cuda)
        self.assertTrue(info.usable)
        self.assertIn("nvidia-smi did not report the CUDA version the driver supports", info.notes)

    def test_the_device_is_looked_up_in_the_pinned_driver_lists(self) -> None:
        # With auto, a driver is installed only for a GPU the pinned
        # release's open kernel module supports (versions.lock.yml nvidia_driver_gpus).
        self.put("/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de\n")
        self.put("/sys/bus/pci/devices/0000:01:00.0/class", "0x030000\n")
        self.put("/sys/bus/pci/devices/0000:01:00.0/device", "0x1287\n")
        lists = {
            "580.1.2": gpu.DriverGpus(frozenset({"1E04"}), frozenset({"1287"})),
            "590.3.4": gpu.DriverGpus(frozenset({"1E04", "1287"})),
        }
        info = gpu.detect_gpu(self.fs(), runner(), "baremetal", lists)
        self.assertEqual((info.pci_device, info.open_module_drivers), ("10de:1287", ["590.3.4"]))
        self.assertEqual(info.proprietary_only_drivers, ["580.1.2"])
        self.put("/sys/bus/pci/devices/0000:01:00.0/device", "0x1e04\n")
        info = gpu.detect_gpu(self.fs(), runner(), "baremetal", lists)
        self.assertEqual(info.open_module_drivers, ["580.1.2", "590.3.4"])
        self.assertEqual(info.proprietary_only_drivers, [])
        self.put("/sys/bus/pci/devices/0000:01:00.0/device", "unreadable\n")
        info = gpu.detect_gpu(self.fs(), runner(), "baremetal", lists)
        self.assertEqual((info.pci_device, info.open_module_drivers), (None, []))
        # The generated lists: the owner's Kepler and Pascal cards get no driver, Turing does;
        # the release supports Pascal only with its proprietary module, Kepler not at all.
        pinned = gpu.load_gpu_lists()["580.196.11"]
        self.assertIn("1E04", pinned.open_module)
        self.assertNotIn("1287", pinned.open_module | pinned.proprietary_only)
        self.assertNotIn("1D01", pinned.open_module)
        self.assertIn("1D01", pinned.proprietary_only)

    def test_amd_is_reported_unsupported_and_vm_without_passthrough(self) -> None:
        self.put("/sys/bus/pci/devices/0000:03:00.0/vendor", "0x1002\n")
        self.put("/sys/bus/pci/devices/0000:03:00.0/class", "0x030000\n")
        info = gpu.detect_gpu(self.fs(), runner(), "vm")
        self.assertFalse(info.present)
        self.assertEqual(info.unsupported_devices, ["0000:03:00.0 (AMD)"])
        self.assertIn("no GPU passthrough", info.notes)

    def test_installed_but_not_loaded(self) -> None:
        self.put("/sys/bus/pci/devices/0000:01:00.0/vendor", "0x10de\n")
        self.put("/sys/bus/pci/devices/0000:01:00.0/class", "0x030200\n")
        info = gpu.detect_gpu(self.fs(), runner({"modinfo nvidia": "filename: x\n"}), "baremetal")
        self.assertEqual(
            (info.present, info.driver_state, info.usable), (True, "installed_not_loaded", False)
        )

    def test_wsl_without_dxg_and_other_classes(self) -> None:
        info = gpu.detect_gpu(self.fs(), runner(), "wsl2")
        self.assertFalse(info.present)
        self.assertTrue(info.probed)
        self.assertFalse(gpu.detect_gpu(self.fs(), runner(), "container").probed)

    def test_wsl_linux_driver_found_by_dkms(self) -> None:
        info = gpu.detect_gpu(
            self.fs(), runner({"dkms status": "nvidia/580, 6.6: installed\n"}), "wsl2"
        )
        self.assertTrue(info.linux_driver_in_wsl)


class ConflictsTest(TempRootCase):
    def detect(self, r: object = None, **kw: object) -> list[tuple[str, str]]:
        args = {
            "env_class": "baremetal",
            "os_id": "ubuntu",
            "systemd_pid1": True,
            "gpu_linux_driver_in_wsl": False,
            "adopt_incus": False,
        }
        args.update(kw)
        report = conflicts.detect_conflicts(self.fs(), r or runner(), **args)  # type: ignore[arg-type]
        return [(c.id, c.severity) for c in report.conflicts]

    def test_clean_host(self) -> None:
        self.assertEqual(self.detect(), [])

    def test_docker_desktop_via_path_and_context(self) -> None:
        self.assertEqual(
            self.detect(runner(which={"docker": "/mnt/wsl/docker-desktop/cli/docker"})),
            [("docker_desktop_wsl", "blocking")],
        )
        r = runner(
            {"docker context ls --format '{{.Name}}'": "default\ndesktop-linux\n"},
            which={"docker": "/usr/bin/docker"},
        )
        self.assertEqual(self.detect(r), [("docker_desktop_wsl", "blocking")])

    def test_snap_docker_and_firewall(self) -> None:
        # LXD and Podman are pre-existing components, judged in components.py.
        r = runner(
            {
                "snap list docker": "docker\n",
                "snap list lxd": "lxd\n",
                "systemctl is-active podman.socket": "active\n",
                "systemctl is-active ufw": "active\n",
                "systemctl is-enabled ufw": "enabled\n",
            }
        )
        self.put("/etc/ufw/ufw.conf", "ENABLED=yes\n")
        report = conflicts.detect_conflicts(
            self.fs(),
            r,
            env_class="baremetal",
            os_id="ubuntu",
            systemd_pid1=True,
            gpu_linux_driver_in_wsl=False,
            adopt_incus=False,
        )
        ids = [(c.id, c.severity) for c in report.conflicts]
        self.assertEqual(ids, [("snap_docker", "blocking")])
        self.assertEqual(report.firewall_backend, "ufw")
        self.assertTrue(report.infos)

    def test_ufw_counts_only_when_it_is_turned_on(self) -> None:
        def backend(
            conf: str | None,
            status: str = "Status: active\n\nTo\n",
            active: str = "active",
            enabled: str = "enabled",
        ) -> tuple[str | None, str]:
            if conf is not None:
                self.put("/etc/ufw/ufw.conf", conf)
            report = conflicts.detect_conflicts(
                self.fs(),
                runner(
                    {
                        "ufw status": status,
                        "systemctl is-active ufw": f"{active}\n",
                        "systemctl is-enabled ufw": f"{enabled}\n",
                    }
                ),
                env_class="baremetal",
                os_id="ubuntu",
                systemd_pid1=True,
                gpu_linux_driver_in_wsl=False,
                adopt_incus=False,
            )
            return report.firewall_manager, report.firewall_backend

        off, on = (None, "nftables"), ("ufw", "ufw")
        self.assertEqual(backend(None), off)
        for conf in (
            "ENABLED=no\n",
            "# ENABLED=yes\nENABLED=no\n",
            "ENABLED=yes\nENABLED=no\n",
            "ENABLED=Yes\n",  # ufw's own service takes only yes and YES
            "NOT_ENABLED=yes\n",
            "ENABLED =yes\n",
            "ENABLED=yes#on\n",
            "LOGLEVEL=low\n",
            "",
        ):
            self.assertEqual(backend(conf), off, conf)
        for conf in (
            "ENABLED=yes\n",
            "#\nENABLED=no\nENABLED=yes\nLOGLEVEL=low\n",
            'ENABLED="yes"\n',
            "ENABLED=YES  # on\n",
            "  export ENABLED=yes; x=1\n",
        ):
            self.assertEqual(backend(conf), on, conf)
        yes, inactive = "ENABLED=yes\n", "Status: inactive\n"
        # After "apt install ufw; ufw enable" the service first runs at the next boot.
        self.assertEqual(backend(yes, active="inactive"), on)
        # After "systemctl stop ufw"; the file edited by hand, and nothing loaded yet.
        self.assertEqual(backend(yes, inactive, "inactive"), off)
        self.assertEqual(backend(yes, inactive), off)
        # Nothing loads its rules at the next boot, or the package is gone.
        self.assertEqual(backend(yes, enabled="disabled"), off)
        self.assertEqual(backend(yes, "", "inactive", "not-found"), off)
        # Without root ufw says nothing: its service has to do.
        self.assertEqual(backend(yes, ""), on)
        self.assertEqual(backend(yes, "", "inactive"), off)

    def test_immutable_variants(self) -> None:
        self.assertEqual(self.detect(os_id="ubuntu-core"), [("immutable_os", "blocking")])
        self.put("/usr/sbin/transactional-update")
        self.put("/proc/mounts", "/dev/sda2 / btrfs ro,relatime 0 0\n")
        self.assertEqual(self.detect(), [("immutable_os", "blocking")])

    def test_non_systemd_is_not_reported_on_wsl2(self) -> None:
        self.assertEqual(self.detect(systemd_pid1=False), [("non_systemd_init", "blocking")])
        self.assertEqual(self.detect(systemd_pid1=False, env_class="wsl2"), [])

    def test_musl_via_ldd(self) -> None:
        self.assertEqual(
            self.detect(runner({"ldd --version": "musl libc (x86_64)\n"})),
            [("musl_libc", "blocking")],
        )

    def test_package_manager_busy(self) -> None:
        self.put("/var/lib/dpkg/updates/0001", "x")
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])

    def test_zypper_pid_and_processes(self) -> None:
        self.put("/run/zypp.pid", "4242\n")
        self.put("/proc/4242/comm", "example\n")
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])

    def test_pkg_process_and_pacman_lock(self) -> None:
        self.put("/proc/77/comm", "dnf\n")
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])
        self.put("/var/lib/pacman/db.lck")
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])

    PYTHON = "/usr/bin/python3"
    DAEMON = "/usr/share/unattended-upgrades/unattended-upgrade-shutdown"
    UPGRADE = "/usr/bin/unattended-upgrade"

    def process(self, pid: int, comm: str, *argv: str) -> None:
        self.put(f"/proc/{pid}/comm", comm + "\n")
        self.put(f"/proc/{pid}/cmdline", "".join(f"{arg}\0" for arg in argv))

    def busy(self, fs: FileSystem | None = None) -> str | None:
        """The message and the remediation of package_manager_busy."""
        report = conflicts.detect_conflicts(
            fs or self.fs(),
            runner(),
            env_class="baremetal",
            os_id="ubuntu",
            systemd_pid1=True,
            gpu_linux_driver_in_wsl=False,
            adopt_incus=False,
        )
        found = [c for c in report.conflicts if c.id == "package_manager_busy"]
        self.assertLessEqual(len(found), 1)
        return f"{found[0].message}. {found[0].remediation}" if found else None

    def test_the_idle_daemon_of_unattended_upgrades_is_not_busy(self) -> None:
        # The kernel cuts the names of both programs to unattended-upgr.
        for python in (self.PYTHON, "/usr/bin/python3.13"):
            with self.subTest(python=python):
                self.process(70, "unattended-upgr", python, self.DAEMON, "--wait-for-signal")
                self.assertEqual(self.detect(), [])

    def test_a_real_upgrade_is_busy_alone_and_beside_the_daemon(self) -> None:
        upgrades = (
            ("unattended-upgr", self.PYTHON, self.UPGRADE),
            ("unattended-upgr", self.PYTHON, self.UPGRADE, "--download-only"),
            ("apt", "apt", "upgrade"),
            ("apt-get", "apt-get", "-y", "install", "jq"),
            ("dpkg", "/usr/bin/dpkg", "--configure", "-a"),
        )
        for beside in (False, True):
            if beside:  # with a lower and a higher PID than the upgrade's
                for pid in (70, 90):
                    self.process(
                        pid, "unattended-upgr", self.PYTHON, self.DAEMON, "--wait-for-signal"
                    )
            for comm, *argv in upgrades:
                with self.subTest(beside=beside, argv=argv):
                    self.process(80, comm, *argv)
                    self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])
                    self.assertIn("(pid 80)", self.busy() or "")
        self.process(80, "bash", "bash")
        self.assertEqual(self.detect(), [])
        self.put("/var/lib/dpkg/updates/0001", "x")
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])

    def test_an_unclear_process_is_busy(self) -> None:
        for argv in (
            (),  # a process that is starting or ending
            (self.PYTHON,),
            (self.PYTHON, self.DAEMON),  # at shutdown: it stops an upgrade or starts one
            (self.PYTHON, self.DAEMON, "--stop-only"),
            (self.PYTHON, self.DAEMON, "--wait-for-signal", "--debug"),
            (self.PYTHON, self.UPGRADE, self.DAEMON, "--wait-for-signal"),
            (self.PYTHON, self.UPGRADE, "--wait-for-signal"),
            ("/bin/sh", self.DAEMON, "--wait-for-signal"),
        ):
            with self.subTest(argv=argv):
                self.process(70, "unattended-upgr", *argv)
                self.assertIn("unattended-upgr is running (pid 70)", self.busy() or "")
        os.unlink(self.fs().host_path("/proc/70/cmdline"))
        self.assertIn("unattended-upgr is running (pid 70)", self.busy() or "")
        os.unlink(self.fs().host_path("/proc/70/comm"))
        self.assertEqual(self.detect(), [("package_manager_busy", "needs_action")])
        self.assertEqual(
            self.busy(),
            "process 70 cannot be read, so a running package operation cannot be ruled out."
            " Run preflight with sudo.",
        )
        # A package manager that can be read is named first.
        self.process(80, "apt", "apt", "upgrade")
        self.assertIn("apt is running (pid 80). Wait for", self.busy() or "")
        self.process(80, "bash", "bash")
        # A process that ended after /proc was listed is no process.
        os.rmdir(self.fs().host_path("/proc/70"))
        fs = self.fs()
        with mock.patch.object(fs, "listdir", lambda path: ["70"] if path == "/proc" else []):
            self.assertIsNone(self.busy(fs))

    def test_a_docker_configuration_is_no_conflict(self) -> None:
        # A Docker Engine that existed before pinka is used as it is (components.py).
        self.put("/etc/docker/daemon.json", "{}\n")
        self.assertEqual(self.detect(), [])

    def test_unmanaged_incus_and_adoption(self) -> None:
        self.put("/var/lib/incus/database/global/db.bin", "x")
        r = runner(which={"incus": "/usr/bin/incus"})
        self.assertEqual(self.detect(r), [("unmanaged_incus", "blocking")])
        self.assertEqual(self.detect(r, adopt_incus=True), [("unmanaged_incus", "warning")])
        self.put("/etc/pinka/managed-incus")
        self.assertEqual(self.detect(r), [])

    def test_linux_driver_in_wsl(self) -> None:
        self.assertEqual(
            self.detect(gpu_linux_driver_in_wsl=True, env_class="wsl2"),
            [("linux_nvidia_driver_in_wsl", "blocking")],
        )


class ForeignPoolTest(TempRootCase):
    """Something that has the name of pinka's Incus pool and is not pinka's."""

    POOL_FILE = "/var/lib/incus/disks/pool0.img"
    VGS = "vgs --noheadings -o vg_name pool0"

    def setUp(self) -> None:
        super().setUp()
        self.group = runner({self.VGS: "  pool0\n"})

    def record(self, *objects: str, **more: object) -> None:
        self.put(
            conflicts.INSTALL_RECORD,
            json.dumps({"added": {"incus_objects": list(objects)}, **more}),
        )

    def found(self, r: FixtureRunner | None = None) -> list[tuple[str, str]]:
        return [
            (c.id, c.severity)
            for c in conflicts.foreign_pool(self.fs(), r or runner(), self.POOL_FILE)
        ]

    def test_a_free_name_is_no_conflict(self) -> None:
        self.mkdir("/var/lib/incus/storage-pools/default")
        self.assertEqual(self.found(), [])

    def test_a_pool_a_loop_file_or_a_volume_group_of_that_name_is_refused(self) -> None:
        refused = [("foreign_pool", "needs_action")]
        self.assertEqual(self.found(self.group), refused)
        self.record("network:pinka-build0", "pool:other")
        self.assertEqual(self.found(self.group), refused)
        self.mkdir("/var/lib/incus/storage-pools/pool0")  # a pool of any driver
        self.assertEqual(self.found(), refused)
        self.put(self.POOL_FILE)
        (conflict,) = conflicts.foreign_pool(self.fs(), self.group, self.POOL_FILE)
        for what in ("storage-pools/pool0", self.POOL_FILE, "vgs pool0"):
            self.assertIn(what, conflict.message)
        # What the operator can do, whoever's it is.
        for way in ("move its instances and volumes", "vgrename", "uninstall first"):
            self.assertIn(way, conflict.remediation)

    def test_the_pool_the_install_record_names_is_pinkas(self) -> None:
        self.record("pool:pool0")
        self.assertEqual(self.found(self.group), [])
        self.record("pool:pool0", legacy=True)
        self.assertEqual(self.found(self.group), [])

    def test_the_pool_an_uninstall_kept_is_pinkas(self) -> None:
        self.put(
            conflicts.KEPT_ACCOUNTS,
            json.dumps({"incus_objects": ["pool:pool0"], "incus_data": False}),
        )
        self.assertEqual(self.found(self.group), [])
        self.put(conflicts.KEPT_ACCOUNTS, json.dumps({"incus_objects": ["pool:other"]}))
        self.assertEqual(self.found(self.group), [("foreign_pool", "needs_action")])

    def test_a_record_this_user_may_not_read_refuses_nothing(self) -> None:
        self.record("network:pinka-build0")
        fs = self.fs()
        with mock.patch.object(fs, "read_text", return_value=None):
            self.assertEqual(conflicts.foreign_pool(fs, self.group, self.POOL_FILE), [])

    def test_a_note_this_user_may_not_read_refuses_nothing(self) -> None:
        self.put(conflicts.KEPT_ACCOUNTS, "{}")
        fs = self.fs()
        self.assertEqual(len(conflicts.foreign_pool(fs, self.group, self.POOL_FILE)), 1)
        with mock.patch.object(fs, "read_text", return_value=None):
            self.assertEqual(conflicts.foreign_pool(fs, self.group, self.POOL_FILE), [])


class ForeignProjectTest(TempRootCase):
    """An Incus project that has the name of one of pinka's and is not pinka's."""

    LIST = "incus query /1.0/projects"
    ACTIVE = "systemctl is-active incus.service"

    def setUp(self) -> None:
        super().setUp()
        self.put("/var/lib/incus/database/global/db.bin")

    def record(self, *objects: str, **more: object) -> None:
        self.put(
            conflicts.INSTALL_RECORD,
            json.dumps({"added": {"incus_objects": list(objects)}, **more}),
        )

    def found(self, *projects: str, answer: object = None) -> list[conflicts.Conflict]:
        listed = json.dumps([f"/1.0/projects/{p}" for p in ("default", *projects)])
        r = runner(
            {self.LIST: answer or listed, self.ACTIVE: "active\n"},
            which={"incus": "/usr/bin/incus"},
        )
        return conflicts.foreign_projects(self.fs(), r)

    def test_free_names_are_no_conflict(self) -> None:
        self.assertEqual(self.found("user-1001", "mainframe", "my-build"), [])

    def test_a_project_the_record_does_not_name_is_refused(self) -> None:
        for recorded in ([], ["project:main2", "pool:main", "project:user-1001"]):
            self.record(*recorded)
            (conflict,) = self.found("main")
            self.assertEqual((conflict.id, conflict.severity), ("foreign_project", "needs_action"))
            self.assertIn("Incus has the project main, which", conflict.message)
        (conflict,) = self.found("main", "build")
        self.assertIn("the project main and the project build", conflict.message)
        self.record("project:build")
        (conflict,) = self.found("main", "build")
        self.assertNotIn("build", conflict.message)
        for way in ("to another project and delete it", "incus project rename", "uninstall first"):
            self.assertIn(way, conflict.remediation)

    def test_the_projects_the_record_names_are_pinkas_and_incus_is_not_asked(self) -> None:
        for legacy in (False, True):
            self.record("project:main", "project:build", legacy=legacy)
            self.assertEqual(self.found("main", "build"), [])
            self.assertEqual(
                conflicts.foreign_projects(
                    self.fs(), runner({}, which={"incus": "/usr/bin/incus"})
                ),
                [],
            )

    def test_an_incus_that_does_not_answer_is_named(self) -> None:
        for answer in (("", 1), "not json", "{}"):
            (conflict,) = self.found(answer=answer)
            self.assertEqual((conflict.id, conflict.severity), ("incus_projects_unread", "warning"))

    def test_an_idle_incus_is_not_started_but_stops_preflight(self) -> None:
        r = Recorder({self.ACTIVE: ("inactive\n", 3)}, which={"incus": "/usr/bin/incus"})
        (conflict,) = conflicts.foreign_projects(self.fs(), r)
        self.assertEqual((conflict.id, conflict.severity), ("incus_not_running", "needs_action"))
        self.assertIn("systemctl start incus", conflict.remediation)
        self.assertNotIn("incus", [c[0] for c in r.ran])

    def test_the_data_of_an_incus_that_is_gone_is_refused(self) -> None:
        # Installing Incus would open it, with whatever projects it holds.
        for recorded in ([], ["project:build"]):
            self.record(*recorded)
            (conflict,) = conflicts.foreign_projects(self.fs(), runner({}))
            self.assertEqual(
                (conflict.id, conflict.severity), ("leftover_incus_data", "needs_action")
            )
            for way in ("--adopt-incus", "move /var/lib/incus away"):
                self.assertIn(way, conflict.remediation)
        # A note of an uninstall that left an Incus of the owner's says nothing of it.
        self.put(
            conflicts.KEPT_ACCOUNTS,
            json.dumps({"incus_objects": ["pool:pool0"], "incus_data": False}),
        )
        self.assertEqual(len(conflicts.foreign_projects(self.fs(), runner({}))), 1)

    def test_the_data_of_pinkas_own_incus_is_not_refused(self) -> None:
        def found() -> list[conflicts.Conflict]:
            return conflicts.foreign_projects(self.fs(), runner({}))

        self.record()
        self.assertEqual(len(found()), 1)
        # An uninstall left it, and an install that took the note over stopped early.
        self.put(conflicts.KEPT_ACCOUNTS, json.dumps({"incus_data": True}))
        self.assertEqual(found(), [])
        self.put(conflicts.KEPT_ACCOUNTS, "{}")
        self.record(kept_incus_data=True)
        self.assertEqual(found(), [])
        # Pinka was installing Incus, or its command is gone.
        self.put(conflicts.INSTALL_RECORD, json.dumps({"added": {"components": {"incus": True}}}))
        self.assertEqual(found(), [])
        self.record("project:main", "project:build")
        self.assertEqual(found(), [])

    def test_without_incus_data_nothing_is_asked(self) -> None:
        fs = self.fs()
        with mock.patch.object(fs, "exists", return_value=False):
            for which in ({}, {"incus": "/usr/bin/incus"}):
                self.assertEqual(conflicts.foreign_projects(fs, runner({}, which=which)), [])

    def test_a_record_this_user_may_not_read_refuses_nothing(self) -> None:
        self.record("network:pinka-build0")
        fs = self.fs()
        r = runner(
            {self.LIST: '["/1.0/projects/main"]', self.ACTIVE: "active\n"},
            which={"incus": "/usr/bin/incus"},
        )
        self.assertEqual(len(conflicts.foreign_projects(fs, r)), 1)
        with mock.patch.object(fs, "read_text", return_value=None):
            self.assertEqual(conflicts.foreign_projects(fs, r), [])


class KeptLabTest(TempRootCase):
    """A lab an uninstall kept where this install would put its research space."""

    RESTORE = "run sudo ./bootstrap/bootstrap.sh --machine <machine> --restore"

    def keep(self, lab_root: object = "/srv/pinka", *, exists: bool = True) -> None:
        self.put(conflicts.KEPT_ACCOUNTS, json.dumps({"lab_root": lab_root, "accounts": []}))
        if exists and isinstance(lab_root, str) and lab_root.startswith("/"):
            self.mkdir(lab_root)

    def found(self, srv_path: str = "/srv/pinka") -> list[tuple[str, str]]:
        return [(c.id, c.severity) for c in conflicts.kept_lab(self.fs(), srv_path)]

    def test_the_kept_lab_root_as_research_space_needs_action(self) -> None:
        self.keep()
        (found,) = conflicts.kept_lab(self.fs(), "/srv/pinka")
        self.assertEqual((found.id, found.severity), ("kept_lab", "needs_action"))
        self.assertEqual(
            found.message,
            "An uninstall kept the lab's data in /srv/pinka, and its accounts, and this "
            "install's research space /srv/pinka is that directory; a new install does not "
            "take kept data over",
        )
        # The two ways forward: the lab restored from its backups in place,
        # once the kept data moved out of the way, or the kept data deleted
        # on purpose; and an uninstall that did not finish run again first.
        self.assertIn(
            "into the research space it had: move /srv/pinka out of the way (for example to "
            f"/srv/pinka.kept), {self.RESTORE}, and delete the moved directory",
            found.remediation,
        )
        self.assertIn(
            "--uninstall --purge-data --machine <machine>, then re-run preflight",
            found.remediation,
        )
        self.assertIn(
            "did not finish, run sudo ./bootstrap/bootstrap.sh --uninstall", found.remediation
        )
        self.assertNotIn("pinka_root", found.remediation)  # it names the kept lab root already
        self.assertNotIn("--srv-path", found.remediation)  # bootstrap has no such option
        # The same directory spelled another way, on either side: named as
        # normalized, and found without following links.
        for spelled in ("/srv/pinka/", "/srv//pinka", "/srv/other/../pinka"):
            (again,) = conflicts.kept_lab(self.fs(), spelled)
            self.assertEqual(
                (again.message, again.remediation), (found.message, found.remediation), spelled
            )
        for spelled in ("/srv//pinka/", "/srv/other/../pinka"):
            self.keep(spelled)
            (again,) = conflicts.kept_lab(self.fs(), "/srv/pinka")
            self.assertEqual(
                (again.message, again.remediation), (found.message, found.remediation), spelled
            )

    def test_a_research_space_inside_or_above_the_kept_lab_root_needs_action(self) -> None:
        self.keep()
        back = "set pinka_root: /srv/pinka in the machine's host_vars file"
        (inside,) = conflicts.kept_lab(self.fs(), "/srv/pinka/new")
        self.assertIn("research space /srv/pinka/new lies inside it;", inside.message)
        # A restore puts the files back below the research space it is given.
        self.assertIn(f"/srv/pinka.kept), {back}", inside.remediation)
        (above,) = conflicts.kept_lab(self.fs(), "/srv")
        self.assertIn("research space /srv holds it;", above.message)
        self.assertIn(f"/srv/pinka.kept), {back}", above.remediation)
        self.assertEqual(self.found("/"), [("kept_lab", "needs_action")])
        self.keep("/")  # a lab root at / holds every research space
        self.assertEqual(self.found("/data/lab"), [("kept_lab", "needs_action")])

    def test_another_research_space_installs(self) -> None:
        self.keep()
        for other in ("/srv/pinka2", "/srv/pink", "/data/pinka", "/srv/lab/pinka"):
            self.assertEqual(self.found(other), [], other)

    def test_symbolic_links_are_followed_on_both_sides(self) -> None:
        # Uninstall locks a linked lab root where it leads, and notes the link.
        self.keep("/srv/pinka", exists=False)
        self.mkdir("/data/lab")
        self.mkdir("/mnt")
        self.meta(
            symlinks={"/srv/pinka": "../data/lab", "/mnt/lab": "/data/lab", "/opt/d": "/data"}
        )
        (real,) = conflicts.kept_lab(self.fs(), "/data/lab")
        self.assertIn(
            "research space /data/lab is that directory with symbolic links followed (the "
            "research space is /data/lab, the kept lab root /data/lab);",
            real.message,
        )
        # The data is moved, not the link; --purge-data removes only the link.
        self.assertIn(
            "move /data/lab, where the link /srv/pinka leads, out of the way (for example to "
            "/data/lab.kept) and remove the link, set pinka_root: /srv/pinka",
            real.remediation,
        )
        self.assertIn(
            "(it removes the link /srv/pinka: delete /data/lab as well)", real.remediation
        )
        (lexical,) = conflicts.kept_lab(self.fs(), "/srv/pinka")
        self.assertIn("move /data/lab, where the link /srv/pinka leads", lexical.remediation)
        self.assertNotIn("pinka_root", lexical.remediation)
        self.assertEqual(self.found("/mnt/lab"), [("kept_lab", "needs_action")])
        self.assertEqual(self.found("/mnt/lab/new"), [("kept_lab", "needs_action")])
        self.assertEqual(self.found("/data"), [("kept_lab", "needs_action")])
        self.assertEqual(self.found("/opt/d/lab"), [("kept_lab", "needs_action")])
        self.assertEqual(self.found("/data/other"), [])
        self.assertEqual(self.found("/opt/d/other"), [])

    def test_a_kept_lab_root_below_a_link(self) -> None:
        # The fixture view does not follow a link above a path by itself.
        self.keep("/opt/d/lab", exists=False)
        self.mkdir("/data/lab")
        self.meta(symlinks={"/opt/d": "/data"})
        (found,) = conflicts.kept_lab(self.fs(), "/opt/d/lab")
        # Moved and purged through the link above it, like a directory.
        self.assertIn(
            "move /opt/d/lab out of the way (for example to /opt/d/lab.kept), run ",
            found.remediation,
        )
        self.assertNotIn("link", found.remediation)
        self.assertEqual(self.found("/data/lab"), [("kept_lab", "needs_action")])
        self.assertEqual(self.found("/data/other"), [])

    def test_links_are_resolved_like_the_kernel(self) -> None:
        self.mkdir("/data/lab")
        chain = {f"/l{n}": f"/l{n + 1}" for n in range(40)}
        self.meta(
            symlinks={
                **chain,
                "/l40": "/data",
                "/opt/d": "/data",
                "/srv/pinka": "/srv/loop",
                "/srv/loop": "/srv/pinka",
            }
        )
        fs = self.fs()
        self.assertEqual(conflicts._resolved(fs, "/l1/lab"), "/data/lab")  # 40 links
        self.assertEqual(conflicts._resolved(fs, "/l0/lab"), "/l0/lab")  # 41: given up
        self.assertEqual(conflicts._resolved(fs, "/srv/pinka/x"), "/srv/pinka/x")  # a loop
        self.assertEqual(conflicts._resolved(fs, "/opt/d/x/../lab"), "/data/lab")
        # ".." after a link leaves where the link leads, as the kernel does.
        self.assertEqual(conflicts._resolved(fs, "/opt/d/../x"), "/x")
        self.assertEqual(conflicts._resolved(fs, "/opt/./d//lab/"), "/data/lab")
        long = "/opt/d/" + "x/" * 2045  # longer than PATH_MAX: given back, not resolved
        self.assertEqual(conflicts._resolved(fs, long), long.rstrip("/"))

    def test_links_on_the_real_host(self) -> None:
        base = os.path.realpath(self.root)
        os.makedirs(os.path.join(base, "data", "lab"))
        os.makedirs(os.path.join(base, "srv"))
        os.symlink("../data/lab", os.path.join(base, "srv", "pinka"))
        os.symlink(os.path.join(base, "data"), os.path.join(base, "d"))
        host = FileSystem("/")
        for path in ("srv/pinka", "srv/pinka/x/..", "srv/pinka/../other", "d/lab", "d/lab/new"):
            given = os.path.join(base, path)
            self.assertEqual(conflicts._resolved(host, given), os.path.realpath(given), path)

    def test_a_link_loop_or_a_dangling_lab_root(self) -> None:
        self.keep("/srv/pinka", exists=False)
        self.meta(symlinks={"/srv/pinka": "/srv/loop", "/srv/loop": "/srv/pinka"})
        self.assertEqual(self.found("/data/lab"), [])  # the loop ends, unresolved
        self.assertEqual(self.found(), [("kept_lab", "needs_action")])
        self.meta(symlinks={"/srv/pinka": "/gone"})  # the link is still there
        (dangling,) = conflicts.kept_lab(self.fs(), "/srv/pinka")
        self.assertIn(
            "into the research space it had: remove the link /srv/pinka, run sudo "
            "./bootstrap/bootstrap.sh --machine <machine> --restore. Or delete",
            dangling.remediation,
        )
        self.assertNotIn("/gone", dangling.remediation)
        self.assertEqual(self.found("/gone"), [("kept_lab", "needs_action")])

    def test_a_kept_lab_root_moved_away_or_no_note_installs(self) -> None:
        self.assertEqual(self.found(), [])
        self.mkdir("/srv/pinka")
        self.assertEqual(self.found(), [])  # a lab root without the note
        self.keep(exists=False)
        os.rmdir(os.path.join(self.root, "srv/pinka"))
        self.assertEqual(self.found(), [])  # the note, its lab root moved away

    def test_a_note_it_cannot_read_names_no_lab(self) -> None:
        self.mkdir("/srv/pinka")
        self.mkdir(conflicts.KEPT_ACCOUNTS)  # not a file: it cannot be read
        self.assertEqual(self.found(), [])
        os.rmdir(os.path.join(self.root, conflicts.KEPT_ACCOUNTS.lstrip("/")))
        for text in ("{", "[]", '"/srv/pinka"', "{}", '{"lab_root": null}', "[" * 100000):
            self.put(conflicts.KEPT_ACCOUNTS, text)
            self.assertEqual(self.found(), [], text[:20])
        for lab_root in (["/srv/pinka"], 7, "srv/pinka", ""):
            self.keep(lab_root)
            self.assertEqual(self.found(), [], lab_root)
        self.keep()
        self.assertEqual(self.found("srv/pinka"), [])  # a relative research space


class TimeSyncTest(unittest.TestCase):
    def test_timesyncd_offset_units(self) -> None:
        for text, value in (("+1.250ms", 0.00125), ("-3us", -3e-6), ("2s", 2.0), ("+1min", 60.0)):
            ts = timesync.detect_timesync(
                runner(
                    {
                        "timedatectl show": "NTPSynchronized=yes\nNTP=no\n",
                        "timedatectl timesync-status": f"       Offset: {text}\n",
                    }
                )
            )
            self.assertAlmostEqual(ts.offset_s or 0.0, value)
            self.assertEqual(ts.source, "timesyncd")
            self.assertTrue(ts.ntp_synchronized)
            self.assertFalse(ts.ntp_service)

    def test_chrony_fast_and_slow(self) -> None:
        for word, sign in (("fast", 1), ("slow", -1)):
            ts = timesync.detect_timesync(
                runner(
                    {
                        "chronyc -n tracking": f"System time     : 0.000500000 seconds {word} of NTP time\n"
                    }
                )
            )
            self.assertAlmostEqual(ts.offset_s or 0.0, sign * 0.0005)
            self.assertEqual(ts.source, "chrony")

    def test_nothing_available(self) -> None:
        ts = timesync.detect_timesync(runner())
        self.assertIsNone(ts.ntp_synchronized)
        self.assertIsNone(ts.offset_s)


if __name__ == "__main__":
    unittest.main()


TCP_HEADER = (
    "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
    "   uid  timeout inode\n"
)


def tcp_line(address: str, port: int, inode: int, state: str = "0A") -> str:
    """A line of /proc/net/tcp* (address already in the kernel's hex form)."""
    return (
        f"   0: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000"
        f" 00000000     0        0 {inode} 1 0000000000000000 100 0 0 10 0\n"
    )


class LabPortTest(TempRootCase):
    PORTS = {"grafana": 18700, "otlp_grpc": 4317}

    def listen(self, port: int, pid: str, cgroup: str, comm: str = "python3") -> None:
        self.put("/proc/net/tcp", TCP_HEADER + tcp_line("0100007F", port, 777))
        self.put(f"/proc/{pid}/comm", comm + "\n")
        self.put(f"/proc/{pid}/cgroup", f"0::{cgroup}\n")
        self.mkdir(f"/proc/{pid}/fd")
        self.meta(symlinks={f"/proc/{pid}/fd/3": "socket:[777]"})

    def test_parse_tcp_tables(self) -> None:
        text = (
            TCP_HEADER
            + tcp_line("0100007F", 18700, 11)
            + tcp_line("00000000", 22, 12)
            + tcp_line("0100007F", 4317, 13, state="01")  # established, not listening
        )
        self.assertEqual(
            lab.parse_tcp_table(text),
            [("127.0.0.1", 18700, "11"), ("0.0.0.0", 22, "12")],  # noqa: S104 - parsed, not bound
        )
        six = TCP_HEADER + tcp_line("00000000000000000000000001000000", 4318, 14)
        self.assertEqual(lab.parse_tcp_table(six), [("::1", 4318, "14")])

    def test_a_process_outside_the_lab_is_reported(self) -> None:
        self.listen(18700, "4242", "/user.slice/user-1000.slice/session-2.scope")
        (found,) = lab.port_conflicts(self.fs(), self.PORTS)
        self.assertEqual((found.id, found.severity), ("lab_port_in_use", "needs_action"))
        self.assertIn("Lab port 18700 (grafana) is in use by python3 (PID 4242)", found.message)
        self.assertIn("ports: {grafana: <free port>}", found.remediation)
        # Moving the lab's port away solves it.
        self.assertEqual(lab.port_conflicts(self.fs(), {"grafana": 18750}), [])

    def test_the_labs_own_listeners_are_not_conflicts(self) -> None:
        for cgroup in (
            "/pinka-services.slice/docker-0123.scope",
            "/system.slice/pinka-inference-control.service",
        ):
            self.listen(18700, "4242", cgroup, comm="grafana")
            self.assertEqual(lab.port_conflicts(self.fs(), self.PORTS), [], cgroup)

    def test_managed_daemons_are_the_labs(self) -> None:
        self.listen(4317, "99", "/system.slice/docker.service", comm="docker-proxy")
        self.put("/etc/docker/daemon.json", '{"bip": "172.30.0.1/24"}\n')
        self.assertEqual(len(lab.port_conflicts(self.fs(), self.PORTS)), 1)
        self.put("/etc/docker/daemon.json", "// Managed by pinka (daemon.json)\n{}\n")
        self.assertEqual(lab.port_conflicts(self.fs(), self.PORTS), [])
        self.listen(4317, "99", "/system.slice/incus.service", comm="incusd")
        self.assertEqual(len(lab.port_conflicts(self.fs(), self.PORTS)), 1)
        self.put("/etc/pinka/managed-incus", "")
        self.assertEqual(lab.port_conflicts(self.fs(), self.PORTS), [])

    def test_a_docker_proxy_to_the_labs_pool_is_the_labs(self) -> None:
        # A Docker that existed before pinka has no managed daemon.json; the
        # proxy of a lab port forwards to a container in the lab's own pool.
        pool = [ipaddress.IPv4Network("172.30.0.0/16")]
        self.listen(4317, "99", "/system.slice/docker.service", comm="docker-proxy")
        argv = ["/usr/bin/docker-proxy", "-proto", "tcp", "-host-ip", "127.0.0.1"]
        for ip, outside in (("172.30.0.5", 0), ("172.17.0.2", 1)):
            cmdline = [*argv, "-host-port", "4317", "-container-ip", ip, "-container-port", "4317"]
            self.put("/proc/99/cmdline", "\0".join(cmdline).encode() + b"\0")
            self.assertEqual(len(lab.port_conflicts(self.fs(), self.PORTS, pool)), outside, ip)
        self.assertEqual(len(lab.port_conflicts(self.fs(), self.PORTS)), 1)

    def test_an_invisible_owner_is_a_warning(self) -> None:
        self.put("/proc/net/tcp6", TCP_HEADER + tcp_line("0" * 32, 18700, 5))
        (found,) = lab.port_conflicts(self.fs(), self.PORTS)
        self.assertEqual((found.id, found.severity), ("lab_port_unknown_owner", "warning"))
        self.assertIn("Run preflight as root", found.remediation)
        self.assertEqual(lab.port_conflicts(self.fs(), {"grafana": 18750}), [])


class VmCollectorAddressTest(TempRootCase):
    DEFAULTS = {
        "vm_collector": {"address": "198.18.0.1", "interface": "pinka-otlp0"},
        "docker_address_pools": [{"base": "172.30.0.0/16", "size": 24}],
        "tailnet": "100.64.0.0/10",
    }

    def check(self, address: str = "198.18.0.1", **commands: object) -> list[str]:
        table = {
            "ip -j addr": json.dumps(commands.get("addr", [])),
            "ip -j route": json.dumps(commands.get("route", [])),
        }
        which = {}
        if "incus" in commands:
            table["incus network list --format json"] = json.dumps(commands["incus"])
            table["systemctl is-active incus.service"] = (
                "active\n" if commands.get("active", True) else "inactive\n"
            )
            which["incus"] = "/usr/bin/incus"
        found = lab.vm_address_conflicts(
            self.fs(), runner(table, which=which), address, self.DEFAULTS
        )
        return [c.message for c in found]

    def test_free_address_and_the_labs_own_interface(self) -> None:
        own = [
            {
                "ifname": "pinka-otlp0",
                "addr_info": [{"family": "inet", "local": "198.18.0.1", "prefixlen": 32}],
            }
        ]
        route = [{"dst": "default", "dev": "eth0"}, {"dst": "192.0.2.0/24", "dev": "eth0"}]
        self.assertEqual(self.check(addr=own, route=route), [])

    def test_every_kind_of_conflict(self) -> None:
        addr = [
            {
                "ifname": "eth1",
                "addr_info": [{"family": "inet", "local": "198.18.0.7", "prefixlen": 15}],
            }
        ]
        (message,) = self.check(addr=addr)
        self.assertIn("interface eth1 has 198.18.0.7/15", message)
        (message,) = self.check(route=[{"dst": "198.18.0.0/24", "dev": "wg0"}])
        self.assertIn("route 198.18.0.0/24 via wg0", message)
        (message,) = self.check("172.30.4.1")
        self.assertIn("Docker address pool 172.30.0.0/16", message)
        self.put("/etc/docker/daemon.json", '{"default-address-pools": [{"base": "10.9.0.0/16"}]}')
        (message,) = self.check("10.9.1.1")
        self.assertIn("Docker address pool 10.9.0.0/16", message)
        incus = [{"name": "r-abc", "config": {"ipv4.address": "10.20.30.1/24"}}]
        (message,) = self.check("10.20.30.9", incus=incus)
        self.assertIn("Incus network r-abc (10.20.30.0/24)", message)
        self.put("/var/lib/incus/database/global/db.bin")
        self.assertEqual(len(self.check("10.20.30.9", incus=incus)), 1)
        (message,) = self.check("10.20.30.9", incus=incus, active=False)
        self.assertIn("preflight does not start it", message)
        (message,) = self.check("100.100.1.1")
        self.assertIn("the tailnet range 100.64.0.0/10", message)
        (message,) = self.check("not-an-address")
        self.assertIn("is not an IPv4 address", message)


class LabRootTest(TempRootCase):
    """The research space must be the lab root the install record and its marker identify."""

    ID = "0123456789abcdef0123456789abcdef"
    OWN = "48 27 254:96 / /srv/pinka rw,relatime shared:30 - ext4 /dev/vdg rw\n"
    ROOTFS = "27 1 254:0 / / rw,relatime - ext4 /dev/vda rw\n"

    def record(self, **identity: object) -> None:
        entry = {
            "path": "/srv/pinka",
            "real": "/srv/pinka",
            "id": self.ID,
            "mount_point": True,
            **identity,
        }
        self.put(conflicts.INSTALL_RECORD, json.dumps({"schema_version": 1, "lab_root": entry}))

    def marker(self, ident: str | None = None, root: str = "/srv/pinka") -> None:
        text = json.dumps({"schema_version": 1, "id": ident or self.ID})
        self.put(f"{root}/{conflicts.LAB_ROOT_MARKER}", text)

    def mounts(self, *lines: str) -> None:
        self.put(conflicts.LAB_ROOT_MOUNTINFO, self.ROOTFS + "".join(lines))

    def found(self, srv: str = "/srv/pinka", kept: bool = False) -> list[conflicts.Conflict]:
        return conflicts.lab_root(self.fs(), srv, kept)

    def test_the_recorded_lab_root_passes(self) -> None:
        self.record()
        self.marker()
        self.mounts(self.OWN)
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found("/srv//pinka/"), [])

    def test_an_unmounted_lab_root_needs_action_naming_each_difference(self) -> None:
        self.record()
        self.mkdir("/srv/pinka")  # the empty mount point
        self.mounts()
        (found,) = self.found()
        self.assertEqual((found.id, found.severity), ("lab_root", "needs_action"))
        self.assertEqual(
            found.message,
            "The lab root /srv/pinka is not the one pinka recorded: /srv/pinka is no mount point "
            "now, and was one when pinka recorded it: is its file system mounted?; its marker "
            ".pinka-lab-root is missing",
        )
        self.assertTrue(found.remediation.startswith("Nothing was changed. Make /srv/pinka"))
        self.assertIn("docs/how-to/uninstall.md (the lab root)", found.remediation)

    def test_another_file_system_a_link_and_another_path(self) -> None:
        self.record()
        self.marker("f" * 32)
        self.mounts(self.OWN)
        (other_fs,) = self.found()
        self.assertIn("its marker .pinka-lab-root is another lab's", other_fs.message)
        self.marker()
        self.meta(symlinks={"/srv": "/data"})
        self.mounts("49 27 254:96 / /data/pinka rw - ext4 /dev/vdg rw\n")
        self.marker(root="/data/pinka")
        (linked,) = self.found()
        self.assertIn(
            "its symbolic links lead to /data/pinka, and to /srv/pinka when pinka recorded it",
            linked.message,
        )
        self.meta()
        self.mounts(self.OWN)
        (moved,) = self.found("/srv/new")
        self.assertIn("the install record names the lab root /srv/pinka", moved.message)
        self.assertIn("set it to /srv/pinka", moved.remediation)

    def test_every_directory_on_the_way_and_every_link_count_only_while_roots_alone(
        self,
    ) -> None:
        self.record(real="/data/pinka", mount_point=False)
        self.mounts()
        self.mkdir("/srv")
        self.marker(root="/data/pinka")
        self.meta(symlinks={"/srv/pinka": "/data/pinka"})
        self.assertEqual(self.found(), [])
        loose = "is not root's alone (root's and writable by neither group nor others)"
        for where, owner_mode in (("/srv", [1000, 0o755]), ("/srv", [0, 0o775]), ("/", [0, 0o757])):
            self.meta(symlinks={"/srv/pinka": "/data/pinka"}, owner_modes={where: owner_mode})
            (found,) = self.found()
            self.assertIn(f"{where}, on the way to /srv/pinka, {loose}", found.message)
        # On the way to the link's target.
        self.meta(symlinks={"/srv/pinka": "/data/pinka"}, owner_modes={"/data": [1000, 0o755]})
        (found,) = self.found()
        self.assertIn(f"/data, on the way to /srv/pinka, {loose}", found.message)
        self.meta(symlinks={"/srv/pinka": "/data/pinka"}, owner_modes={"/srv/pinka": [1000, 0o777]})
        (found,) = self.found()
        self.assertIn("the symbolic link /srv/pinka is not root's", found.message)

    def test_a_directory_on_the_way_without_a_link_counts_too(self) -> None:
        self.record()
        self.mounts(self.OWN)
        self.marker()
        self.assertEqual(self.found(), [])
        self.meta(owner_modes={"/srv": [1000, 0o755]})
        (found,) = self.found()
        self.assertIn(
            "/srv, on the way to /srv/pinka, is not root's alone (root's and writable by neither "
            "group nor others)",
            found.message,
        )

    def test_without_an_identity_only_the_directories_on_the_way_count(self) -> None:
        # A record without an identity (the first run of an install made before lab
        # roots were recorded), then no record at all (a first install).
        self.put(conflicts.INSTALL_RECORD, json.dumps({"schema_version": 1}))
        self.mkdir("/srv/pinka")
        loose = "is not root's alone (root's and writable by neither group nor others)"
        for first in (True, False):
            if not first:
                os.unlink(os.path.join(self.root, conflicts.INSTALL_RECORD.lstrip("/")))
            self.meta()
            self.assertEqual(self.found(), [])
            # A directory on the way that does not exist yet: the layout role makes it.
            self.assertEqual(self.found("/srv/new/deep/pinka"), [])
            for where, owner_mode in (("/srv", [1000, 0o755]), ("/", [0, 0o775])):
                self.meta(owner_modes={where: owner_mode})
                (found,) = self.found()
                self.assertEqual((found.id, found.severity), ("lab_root", "needs_action"))
                self.assertIn(
                    f"The lab root /srv/pinka cannot be recorded safely: "
                    f"{where}, on the way to /srv/pinka, {loose}",
                    found.message,
                )
                self.assertIn("Nothing was changed. Set pinka_root", found.remediation)
                self.assertIn("chown -h root", found.remediation)
                # Existing directories above a missing one count too.
                (found,) = self.found("/srv/new/pinka")
                self.assertIn(f"{where}, on the way to /srv/new/pinka, {loose}", found.message)
            # A link on the way, and the directories on the way to its target.
            self.mkdir("/data/pinka")
            self.meta(symlinks={"/srv/pinka": "/data/pinka"})
            self.assertEqual(self.found(), [])
            self.meta(symlinks={"/srv/pinka": "/data/pinka"}, owner_modes={"/data": [1000, 0o755]})
            (found,) = self.found()
            self.assertIn(f"/data, on the way to /srv/pinka, {loose}", found.message)
            self.meta(
                symlinks={"/srv/pinka": "/data/pinka"}, owner_modes={"/srv/pinka": [1000, 0o777]}
            )
            (found,) = self.found()
            self.assertIn("the symbolic link /srv/pinka is not root's", found.message)
            self.meta()

    def test_a_record_without_an_identity_is_no_kept_lab(self) -> None:
        # With an install record, a marker is no kept lab: kept_lab needs no record at all.
        self.put(conflicts.INSTALL_RECORD, json.dumps({"schema_version": 1}))
        self.marker()
        self.assertEqual(self.found(), [])

    def test_a_kept_lab_below_a_loose_directory_is_named_both_ways(self) -> None:
        self.marker()
        self.meta(owner_modes={"/srv": [1000, 0o755]})
        self.assertEqual([c.id for c in self.found()], ["lab_root", "kept_lab"])
        self.assertEqual([c.id for c in self.found(kept=True)], ["lab_root"])

    def test_a_damaged_record_needs_action(self) -> None:
        self.put(conflicts.INSTALL_RECORD, "{not json")
        (found,) = self.found()
        self.assertIn("the install record's lab_root entry is damaged", found.message)

    def test_a_marker_without_a_record_is_a_kept_lab(self) -> None:
        self.marker()
        (found,) = self.found()
        self.assertEqual((found.id, found.severity), ("kept_lab", "needs_action"))
        self.assertIn(
            "/srv/pinka holds the marker of a lab root pinka installed before", found.message
        )
        self.assertIn("move /srv/pinka out of the way", found.remediation)
        # Once: kept_lab named it already from the kept-accounts note.
        self.assertEqual(self.found(kept=True), [])
        self.assertIn("remove the marker /srv/pinka/.pinka-lab-root on purpose", found.remediation)
        self.assertIn("move /srv/pinka out of the way", found.remediation)
        # Not a marker pinka writes: nothing.
        self.put(f"/srv/pinka/{conflicts.LAB_ROOT_MARKER}", "{}")
        self.assertEqual(self.found(), [])
        # A link at the marker's name: nothing either (never followed).
        self.marker(root="/data")
        self.meta(
            symlinks={
                f"/srv/pinka/{conflicts.LAB_ROOT_MARKER}": f"/data/{conflicts.LAB_ROOT_MARKER}"
            }
        )
        self.assertEqual(self.found(), [])

    def test_a_marker_behind_a_link_in_a_parent_names_where_it_lies(self) -> None:
        self.meta(symlinks={"/srv": "/data"})
        self.marker(root="/data/pinka")
        (found,) = self.found()
        self.assertEqual(found.id, "kept_lab")
        self.assertIn("move /data/pinka out of the way", found.remediation)
        self.assertNotIn("where the link", found.remediation)  # /srv/pinka is no link itself

    def test_an_unfinished_purge_refuses_any_install(self) -> None:
        identity = {"path": "/srv/a", "real": "/srv/a", "id": self.ID, "purging": True}
        self.put(
            conflicts.KEPT_ACCOUNTS,
            json.dumps({"lab_root": "/srv/a", "lab_root_identity": identity}),
        )
        (found,) = conflicts.unfinished_purge(self.fs())
        self.assertEqual((found.id, found.severity), ("kept_lab", "needs_action"))
        self.assertIn("was deleting the lab data in /srv/a and did not finish", found.message)
        self.assertIn("--uninstall --purge-data", found.remediation)
        carried = {
            "lab_root": "/srv/b",
            "kept_lab_roots": [{"path": "/srv/a", "identity": identity}],
        }
        self.put(conflicts.KEPT_ACCOUNTS, json.dumps(carried))
        self.assertEqual(len(conflicts.unfinished_purge(self.fs())), 1)
        self.put(conflicts.KEPT_ACCOUNTS, json.dumps({"lab_root": "/srv/a"}))
        self.assertEqual(conflicts.unfinished_purge(self.fs()), [])
        # An interrupted --purge-data writes no note: its marks are in the install record.
        record = {"schema_version": 1, "kept_lab_roots": [{"path": "/srv/a", "identity": identity}]}
        self.put(conflicts.INSTALL_RECORD, json.dumps(record))
        (found,) = conflicts.unfinished_purge(self.fs())
        self.assertIn("/srv/a", found.message)

    def test_a_lab_root_kept_by_an_earlier_install_stays_guarded(self) -> None:
        # Install 1 at /srv/a, kept; install 2 at /srv/b: its record carries /srv/a on; the
        # note an uninstall of install 2 writes carries it on as well.
        self.mkdir("/srv/a")
        self.put(
            conflicts.INSTALL_RECORD,
            json.dumps({"schema_version": 1, "kept_lab_roots": [{"path": "/srv/a"}]}),
        )
        for srv in ("/srv/a", "/srv/a/sub", "/srv"):
            (found,) = conflicts.kept_lab(self.fs(), srv)
            self.assertEqual(found.id, "kept_lab", srv)
            # Never a restore into it, nor a purge that would take the lab installed since.
            self.assertIn("holds the data an install before the last one kept", found.remediation)
            self.assertNotIn("--purge-data", found.remediation)
            self.assertNotIn("--restore", found.remediation)
        self.assertEqual(conflicts.kept_lab(self.fs(), "/srv/b"), [])
        os.unlink(os.path.join(self.root, conflicts.INSTALL_RECORD.lstrip("/")))
        self.put(
            conflicts.KEPT_ACCOUNTS,
            json.dumps({"lab_root": "/srv/b", "kept_lab_roots": [{"path": "/srv/a"}]}),
        )
        (found,) = conflicts.kept_lab(self.fs(), "/srv/a/sub")
        self.assertIn("kept the lab's data in /srv/a", found.message)
