"""Run the probes' collectors against a fake /proc, /sys and /dev tree, with
every external command stubbed, so the sysfs-walking code is exercised
without a Pi (and without sudo)."""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import pty
import shutil
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

import pytest

from id_bus_fixtures import WAVESHARE_BLOB, SimBus, SimEeprom
from rpi_hwid import fpga, probe, tinytapeout
from rpi_hwid.model import FpgaBoard


@pytest.fixture(autouse=True)
def _no_bus_settle(monkeypatch):
    """A fake tree's I2C node appears when the stub makes it or never, so
    no test waits the real settle time for one that will not come."""
    monkeypatch.setattr(probe, "BUS_SETTLE_S", 0.0, raising=False)


def _w(root, rel, content):
    path = root / rel.lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return path


def _iface(root, name, mac, driver, bus="platform"):
    """One interface in a fake sysfs, with `driver` bound to it."""
    _w(root, f"/sys/class/net/{name}/address", mac + "\n")
    dev = root / f"sys/devices/fake/{name}"
    dev.mkdir(parents=True, exist_ok=True)
    (root / f"sys/class/net/{name}/device").symlink_to(dev)
    drv = root / f"sys/bus/{bus}/drivers/{driver}"
    drv.mkdir(parents=True, exist_ok=True)
    (dev / "driver").symlink_to(drv)


def test_signal_says_which_evidence_settled_each_interface(tmp_path, monkeypatch):
    """The same `onboard` boolean is not equally well established.

    On a Broadcom-OUI board both verdicts are positive: the wired port's MAC
    is one the board derives, and the dongle's provably is not. That is the
    distinction a consumer asserting against `onboard` needs, and it is
    invisible in the boolean.
    """
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    serial = "000000004fe3e7e4"                    # pi-sw1-p10, a 3B+
    own_eth = probe.board_macs(serial)
    eth = next(m for m, k in own_eth.items() if k == "eth")
    _iface(tmp_path, "eth0", eth, "lan78xx")
    _iface(tmp_path, "eth1", "00:e0:4c:68:01:03", "r8152", bus="usb")

    by_name = {i["name"]: i for i in probe.net_interfaces(serial)}
    assert by_name["eth0"]["onboard"] is True
    assert by_name["eth0"]["signal"] == "derived-mac"
    assert by_name["eth1"]["onboard"] is False
    assert by_name["eth1"]["signal"] == "unmatched-mac"


def test_a_board_that_derives_no_macs_says_so_rather_than_implying_proof(
        tmp_path, monkeypatch):
    """A Pi 5's dongle is removable on the driver list's word alone.

    Same boolean as the 3B+ case above, weaker grounds: nothing here
    positively established anything, so the signal must not read the same.
    """
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    _iface(tmp_path, "eth0", "98:fe:54:13:f5:75", "macb")
    _iface(tmp_path, "eth1", "00:e0:4c:68:01:03", "r8152", bus="usb")

    by_name = {i["name"]: i for i in probe.net_interfaces("d88100008543dc30")}
    assert by_name["eth0"]["signal"] == "driver"      # onboard, but not proven
    assert by_name["eth1"]["signal"] == "no-derived-macs"
    assert by_name["eth1"]["onboard"] is False


def _pi5_tree(root):
    _w(root, "/proc/device-tree/model", "Raspberry Pi 5 Model B Rev 1.1\0")
    _w(root, "/proc/device-tree/compatible", "raspberrypi,5-model-b\0brcm,bcm2712\0")
    _w(root, "/proc/device-tree/serial-number", "c36b093f773d46b8\0")
    _w(root, "/proc/meminfo", "MemTotal:        1006740 kB\n")
    _w(root, "/proc/cpuinfo", "processor\t: 0\nRevision\t: a04171\nSerial\t\t: c36b093f773d46b8\n")
    _w(root, "/proc/device-tree/chosen/power/max_current", struct.pack(">I", 3000))
    _w(root, "/proc/device-tree/chosen/power/usbpd_power_data_objects", b"\0" * 28)
    _w(root, "/proc/device-tree/cooling_fan/status", "okay\0")
    _w(root, "/sys/class/hwmon/hwmon2/name", "pwmfan\n")
    _w(root, "/sys/class/hwmon/hwmon2/fan1_input", "2471\n")
    # onboard ethernet (macb) and a Realtek dongle on usb 2-1
    _w(root, "/sys/class/net/eth0/address", "98:fe:54:13:f5:75\n")
    _w(root, "/sys/class/net/eth0/speed", "1000\n")
    (root / "sys/class/net/eth0/device").mkdir(parents=True)
    _w(root, "/sys/devices/platform/axi/1000120000.pcie/1f00100000.ethernet/x", "")
    (root / "sys/class/net/eth0/device/driver").symlink_to(
        root / "sys/bus/platform/drivers/macb")
    (root / "sys/bus/platform/drivers/macb").mkdir(parents=True)
    _w(root, "/sys/class/net/eth1/address", "00:e0:4c:68:01:03\n")
    _w(root, "/sys/class/net/eth1/speed", "100\n")
    dev = root / ("sys/devices/platform/axi/1000120000.pcie/1f00200000.usb/"
                  "xhci-hcd.0/usb2/2-1/2-1:1.0")
    dev.mkdir(parents=True)
    (root / "sys/class/net/eth1/device").symlink_to(dev)
    (root / "sys/bus/usb/drivers/r8152").mkdir(parents=True)
    (dev / "driver").symlink_to(root / "sys/bus/usb/drivers/r8152")
    for k, v in (("idVendor", "0bda"), ("idProduct", "8153"), ("manufacturer", "Realtek"),
                 ("product", "USB 10/100/1000 LAN"), ("serial", "001000001"),
                 ("version", " 3.00"), ("speed", "5000")):
        _w(root, "/sys/bus/usb/devices/2-1/" + k, v + "\n")
    _w(root, "/sys/bus/usb/devices/usb2/idVendor", "1d6b\n")
    _w(root, "/sys/bus/usb/devices/usb2/idProduct", "0003\n")
    # a Tiny Tapeout demo board (MicroPython RP2040) on usb 1-1.2, its CDC
    # ACM interface bound to ttyACM0, and a Pico in BOOTSEL mode on 1-1.3
    for k, v in (("idVendor", "2e8a"), ("idProduct", "0005"), ("manufacturer", "MicroPython"),
                 ("product", "Board in FS mode"), ("serial", "E6614C311B7A7A37")):
        _w(root, "/sys/bus/usb/devices/1-1.2/" + k, v + "\n")
    (root / "sys/bus/usb/devices/1-1.2:1.0/tty/ttyACM0").mkdir(parents=True)
    (root / "sys/bus/usb/devices/1-1.2:1.1").mkdir(parents=True)
    for k, v in (("idVendor", "2e8a"), ("idProduct", "0003"), ("product", "RP2 Boot"),
                 ("serial", "E0C9125B0D9B")):
        _w(root, "/sys/bus/usb/devices/1-1.3/" + k, v + "\n")
    # the Acorn on PCIe, plus the RP1 which is not a board
    for slot, vend, dev_id, cls, res, sub in (
        ("0001:01:00.0", "0x1e24", "0x021f", "0x120000",
         "0x1b00000000 0x1b0001ffff 0x40200\n0x1b00100000 0x1b0010ffff 0x40200\n0 0 0\n",
         ("0x1e24", "0x021f")),
        ("0000:01:00.0", "0x1de4", "0x0001", "0x020000",
         "0x1f00000000 0x1f00003fff 0x40200\n0x1f00400000 0x1f007fffff 0x40200\n",
         ("0x1de4", "0x0001")),
        ("0001:00:00.0", "0x14e4", "0x2712", "0x060400", "", ("0x0000", "0x0000")),
    ):
        _w(root, f"/sys/bus/pci/devices/{slot}/vendor", vend + "\n")
        _w(root, f"/sys/bus/pci/devices/{slot}/device", dev_id + "\n")
        _w(root, f"/sys/bus/pci/devices/{slot}/class", cls + "\n")
        _w(root, f"/sys/bus/pci/devices/{slot}/resource", res)
        _w(root, f"/sys/bus/pci/devices/{slot}/subsystem_vendor", sub[0] + "\n")
        _w(root, f"/sys/bus/pci/devices/{slot}/subsystem_device", sub[1] + "\n")


def _orange_pi_pc_tree(root):
    """The pool's Orange Pi PC, as captured from pi-sw2-p22 on 2026-09-11:
    the device tree U-Boot hands the kernel (model, compatible, the serial#
    it built from the SID), the 32-bit kernel's cpuinfo (which repeats that
    serial and prints a meaningless Revision), MemTotal, the sunxi-sid
    nvmem, the H3's EMAC on dwmac-sun8i, and a CDC-ECM gadget interface.

    The SID words are the ones actually in the board's e-fuses, so the
    CRC-32 rule below is checked against hardware rather than against
    itself: U-Boot's derivation reproduces the device-tree serial exactly.
    There is no /etc/armbian-release: this board netboots the pool's
    Raspbian armhf root, the same one the Pi rigs use."""
    _w(root, "/proc/device-tree/model", "Xunlong Orange Pi PC\0")
    _w(root, "/proc/device-tree/compatible", "xunlong,orangepi-pc\0allwinner,sun8i-h3\0")
    _w(root, "/proc/device-tree/serial-number", "02c000812eb7a34e\0")
    _w(root, "/proc/cpuinfo",
       "processor\t: 0\nmodel name\t: ARMv7 Processor rev 5 (v7l)\nCPU part\t: 0xc07\n"
       "Hardware\t: Allwinner sun8i Family\nRevision\t: 0000\nSerial\t\t: 02c000812eb7a34e\n")
    _w(root, "/proc/meminfo", "MemTotal:        1016504 kB\nMemFree:          612340 kB\n")
    # the e-fuses as read off the board, little-endian words
    _w(root, "/sys/bus/nvmem/devices/sunxi-sid0/nvmem",
       bytes.fromhex("8100c0022046d03514880579940a1c40") + b"\0" * 240)
    _w(root, "/sys/class/net/eth0/address", "02:81:2e:b7:a3:4e\n")
    _w(root, "/sys/class/net/eth0/speed", "100\n")
    emac = root / "sys/devices/platform/soc/1c30000.ethernet"
    emac.mkdir(parents=True)
    (root / "sys/class/net/eth0/device").symlink_to(emac)
    (root / "sys/bus/platform/drivers/dwmac-sun8i").mkdir(parents=True)
    (emac / "driver").symlink_to(root / "sys/bus/platform/drivers/dwmac-sun8i")
    _w(root, "/sys/class/net/usb0/address", "aa:8f:2b:0c:11:3e\n")
    gadget = root / "sys/devices/platform/soc/1c19000.usb/musb-hdrc.2.auto/gadget.0"
    gadget.mkdir(parents=True)
    (root / "sys/class/net/usb0/device").symlink_to(gadget)
    _w(root, "/sys/bus/usb/devices/usb1/idVendor", "1d6b\n")
    _w(root, "/sys/bus/usb/devices/usb1/idProduct", "0002\n")


@pytest.fixture
def opi_root(tmp_path, monkeypatch):
    _orange_pi_pc_tree(tmp_path)
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    calls = []

    def fake_sh(args, timeout=15):
        calls.append(args)
        return ""
    monkeypatch.setattr(probe, "sh", fake_sh)
    return tmp_path, calls


def test_collect_orange_pi_pc(opi_root):
    _root, calls = opi_root
    d = probe.collect()
    assert d["board"] == "opi"
    assert d["model"] == "Xunlong Orange Pi PC"
    assert d["compatible"] == ["xunlong,orangepi-pc", "allwinner,sun8i-h3"]
    assert d["serial"] == "02c000812eb7a34e"
    assert d["cpuinfo_serial"] == "02c000812eb7a34e"
    assert d["sid"] == ["0x02c00081", "0x35d04620", "0x79058814", "0x401c0a94"]
    assert d["sid_serial"] == "02c000812eb7a34e", "U-Boot's rule reproduces the DT serial"
    assert d["revision"] is None, "cpuinfo's 0000 is not a revision code"
    assert d["mem_kb"] == 1016504
    assert d["armbian"] is None, "the pool's Orange Pis netboot Raspbian, not Armbian"
    assert d["hat_fw"] is None
    assert d["hat_eeproms"] == {}
    assert d["header_i2c"] is None, "this fake tree has no /dev/i2c-0 to scan"
    assert d["throttled"] is None
    assert d["pi5"] is False
    assert calls == [], "no sudo, dtparam or vcgencmd on a board without them"
    ifaces = {i["name"]: i for i in d["interfaces"]}
    assert ifaces["eth0"]["onboard"] is True
    assert ifaces["eth0"]["driver"] == "dwmac-sun8i"
    assert ifaces["eth0"]["kind"] == "eth"
    assert ifaces["usb0"]["onboard"] is False
    assert ifaces["usb0"]["kind"] == "other"
    assert ifaces["usb0"]["usb"] is None, "a gadget is not a USB device on the host side"
    assert d["usb_net"] == []
    assert d["header_buses_read"] == {"id": False, "user": False}
    v = probe.verdict(d)
    # An Orange Pi declares both header buses but has no command to bring
    # one up (Armbian needs a reboot for an overlay), so a tree without
    # them is a header that went unlooked-at -- which is not the same
    # answer as an empty one, and says so.
    assert v["header"] == ["nothing identifiable on the header, and it was not fully read"]
    assert any("header id and user bus could not be read (i2c-1, i2c-0)" in e
               for e in v["evidence"])
    assert "no power sensing" in v["power"]
    assert any(e.startswith("Allwinner SID 0x02c00081") for e in v["evidence"])
    assert not any(e.startswith("Armbian") for e in v["evidence"])
    s = v["summary"]
    assert s["model"] == "Xunlong Orange Pi PC"
    assert s["serial"] == "02c000812eb7a34e"
    assert s["revision"] is None
    assert s["compatible"] == "xunlong,orangepi-pc allwinner,sun8i-h3"
    assert s["memory"] == "1 GB"
    assert s["header"] == []
    assert s["hat_uuid"] is None
    assert s["power_class"] == "undetermined"
    # an Allwinner board derives none either: U-Boot's rule, not Broadcom's
    assert s["macs"] == [
        {"kind": "eth", "mac": "02:81:2e:b7:a3:4e", "signal": "driver"}]
    assert s["usb_net"] == []
    assert s["rtc_battery"] is None
    assert s["fan"] is None
    assert s["max_current_ma"] is None
    assert s["ext5v_v"] is None


def test_orange_pi_serial_falls_back_to_the_sid(opi_root):
    """A device tree without /serial-number and a cpuinfo Serial of zeros
    (an older U-Boot) leave the SID as the only source."""
    root, _calls = opi_root
    (root / "proc/device-tree/serial-number").unlink()
    _w(root, "/proc/cpuinfo", "Hardware\t: Allwinner sun8i Family\nRevision\t: 0000\n"
                              "Serial\t\t: 0000000000000000\n")
    d = probe.collect()
    assert d["serial"] == "02c000812eb7a34e"
    assert d["cpuinfo_serial"] == "0000000000000000"
    v = probe.verdict(d)
    assert v["summary"]["serial"] == "02c000812eb7a34e"
    assert probe.headline(d) == "Xunlong Orange Pi PC  serial 02c000812eb7a34e"


@pytest.mark.parametrize(("kb", "want"), [
    (None, None), (1015636, "1 GB"), (443212, "512 MB"), (4143120, "4 GB"),
    (8167424, "8 GB"), (16523456, "16 GB"), (31171676, "32 GB"), (70000000, "128 GB"),
])
def test_nominal_memory(kb, want):
    assert probe.nominal_memory(kb) == want


def test_board_kind():
    assert probe.board_kind("Raspberry Pi 5 Model B Rev 1.0",
                            ["raspberrypi,5-model-b", "brcm,bcm2712"]) == "rpi"
    assert probe.board_kind("Raspberry Pi Zero W Rev 1.1", []) == "rpi"
    assert probe.board_kind("Xunlong Orange Pi PC",
                            ["xunlong,orangepi-pc", "allwinner,sun8i-h3"]) == "opi"
    assert probe.board_kind("", ["xunlong,orangepi-zero", "allwinner,sun8i-h2-plus"]) == "opi"
    assert probe.board_kind("MinnowBoard Turbot", []) == "other"


@pytest.fixture
def fake_root(tmp_path, monkeypatch):
    _pi5_tree(tmp_path)
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    monkeypatch.setattr(fpga, "ROOT", str(tmp_path))
    monkeypatch.setattr(tinytapeout, "ROOT", str(tmp_path))
    # no sudo, no vcgencmd, no openFPGALoader here: every command answers
    # what it would on a machine lacking the tool, and the PMIC line is fed
    # by the one stub that matters
    def fake_sh(args, timeout=15):
        if args[-1:] == ["pmic_read_adc"]:
            return ("EXT5V_V volt(24)=5.33990000V\nBATT_V volt(25)=3.26000000V\n")
        if args == ["vcgencmd", "get_throttled"]:
            return "throttled=0x0"
        return ""
    monkeypatch.setattr(probe, "sh", fake_sh)
    monkeypatch.setattr(fpga, "sh", fake_sh)
    # Nothing that changes the host can succeed here, as on a machine
    # without passwordless sudo, and a header-bus read needs no command: the
    # user bus is up and read through /dev/i2c-1, and the ID bus is the bare
    # simulated one (conftest.bare_header_buses).
    _w(tmp_path, "/dev/i2c-1", "")

    def no_change(args, timeout=15):
        raise probe.CommandFailedError(f"`{' '.join(args)}` exited 1: not on this machine")
    monkeypatch.setattr(probe, "sh_checked", no_change)
    # nor any fpgas-acorn-verify, which runs under sudo: a stub that says it
    # was not run, so no test reaches the real thing whatever `which` answers
    monkeypatch.setattr(fpga, "sh_split", lambda args, timeout=15: ("", "stub: not run"))
    monkeypatch.setattr(fpga, "sh_split_timed",
                        lambda args, timeout=15: ("", "stub: not run", False))
    return tmp_path


def test_collect_walks_the_tree(fake_root):
    d = probe.collect()
    assert d["model"] == "Raspberry Pi 5 Model B Rev 1.1"
    assert d["board"] == "rpi"
    assert d["serial"] == "c36b093f773d46b8"
    assert d["revision"] == "a04171"
    assert d["sid"] is None
    assert d["pi5"] is True
    assert d["max_current_ma"] == 3000
    assert d["usbpd_pdos"] == []
    assert d["ext5v_v"] == pytest.approx(5.3399)
    assert d["rtc_batt_v"] == pytest.approx(3.26)
    assert d["fan_dt"] == "okay"
    assert d["fan_rpm"] == 2471
    assert d["cameras"] == []           # looked, and this tree has none
    assert d["hat_fw"] is None
    assert d["hat_eeproms"] == {}
    # both header buses read, and nothing on either: the ID bus through its
    # GPIO lines, the user bus (already up) through /dev/i2c-1
    assert d["header_i2c"] == []
    assert d["header_buses_read"] == {"id": True, "user": True}
    assert d["throttled"] == "0x0"
    ifaces = {i["name"]: i for i in d["interfaces"]}
    assert ifaces["eth0"]["onboard"] is True
    assert ifaces["eth0"]["driver"] == "macb"
    assert ifaces["eth1"]["onboard"] is False
    assert ifaces["eth1"]["usb"] == "2-1"
    (adapter,) = d["usb_net"]
    assert adapter["vidpid"] == "0bda:8153"
    assert adapter["bcd_usb"] == "3.00"
    assert adapter["kind"] == "ethernet"
    v = probe.verdict(d)
    # a Pi 5 derives no MACs, so the driver list is all that settled this
    assert v["summary"]["macs"] == [
        {"kind": "eth", "mac": "98:fe:54:13:f5:75", "signal": "driver"}]
    assert ifaces["eth1"]["signal"] == "no-derived-macs"
    assert adapter["signal"] == "no-derived-macs"
    assert v["summary"]["power_class"] == "ambiguous"
    assert v["summary"]["rtc_battery"] is True
    assert v["summary"]["compatible"] == "raspberrypi,5-model-b brcm,bcm2712"
    assert v["summary"]["memory"] == "1 GB"


def test_fpga_collect_finds_the_acorn_not_the_rp1(fake_root):
    f = fpga.collect_fpga()
    ids = {p["id"]: p for p in f["pcie"]}
    assert "1e24:021f" in ids
    assert ids["1e24:021f"]["bars"] == [128 << 10, 64 << 10]
    assert "14e4:2712" not in ids, "the root port is a bridge, not an endpoint"
    assert f["boards"][0]["kind"] == "acorn"
    assert f["summary"] == [{"kind": "acorn"}]
    assert f["jtag"] is None


def test_fpga_jtag_without_either_tool_is_an_error_record(fake_root, monkeypatch):
    # Stubbed rather than left to the real `which`: with openocd now a
    # fallback, a developer who happens to have it installed would otherwise
    # have the suite run `sudo openocd` against their own machine's GPIO.
    monkeypatch.setattr(fpga, "sh", lambda *a, **k: "")
    f = fpga.collect_fpga(jtag=True)
    assert f["jtag"]["error"] == "openFPGALoader not installed"


# The two raw shifts below were taken off real boards, each on a host that
# also had openFPGALoader, and each openFPGALoader answer is what the
# transform has to reproduce. They pin the bit order: a DNA that is subtly
# wrong still looks like a DNA, and names.netv2_name is a pure function of it,
# so a wrong transform would mint a plausible but permanently wrong name onto
# a printed sticker.
DNA_SHIFTS = [
    # rpi5-netv2's NeTV2 (XC7A100T) over the GPIO harness
    ("3a109dc672342e63", "0x00742c4e63b9085c"),
    # an Arty A7-35T (210319B301DE) over its own Digilent FT2232
    ("3A1578A440A14647", "0x00628502251ea85c"),
]


@pytest.mark.parametrize(("raw", "expected"), DNA_SHIFTS)
def test_openocd_dna_transform_matches_openfpgaloader(raw, expected, fake_root, monkeypatch):
    monkeypatch.setattr(fpga, "sh", lambda *a, **k: "/usr/bin/openocd")
    monkeypatch.setattr(fpga, "openocd_adapter", lambda *a, **k: ["adapter driver dummy"])
    monkeypatch.setattr(fpga, "sh_all", lambda *a, **k: (
        "Info : JTAG tap: fpga.tap tap/device found: 0x0362d093 (mfg: 0x049 (Xilinx))\n"
        f"RAWDNA={raw}\n"))
    assert fpga.openocd_probe()["dna"] == expected


def test_openocd_names_the_cable_it_used(fake_root, monkeypatch):
    # fpga_verdict splits netv2 from arty on this key, so it has to be right.
    monkeypatch.setattr(fpga, "sh", lambda *a, **k: "/usr/bin/openocd")
    monkeypatch.setattr(fpga, "openocd_adapter", lambda *a, **k: ["adapter driver dummy"])
    monkeypatch.setattr(fpga, "sh_all", lambda *a, **k:
                        "tap/device found: 0x0362d093 (mfg: 0x049 (Xilinx))")
    assert fpga.openocd_probe()["cable"] == "gpio"
    assert fpga.openocd_probe("210319B301DE")["cable"] == "digilent"


@pytest.mark.parametrize("raw", ["0000000000000000", "ffffffffffffffff"])
def test_openocd_refuses_a_dead_chains_dna(raw, fake_root, monkeypatch):
    # All-zero or all-ones is an absent or unpowered chain. The idcode still
    # stands; only the DNA is withheld, so the board is labelled but unnamed.
    monkeypatch.setattr(fpga, "sh", lambda *a, **k: "/usr/bin/openocd")
    monkeypatch.setattr(fpga, "openocd_adapter", lambda *a, **k: ["adapter driver dummy"])
    monkeypatch.setattr(fpga, "sh_all", lambda *a, **k: (
        f"tap/device found: 0x0362d093 (mfg: 0x049 (Xilinx))\nRAWDNA={raw}\n"))
    res = fpga.openocd_probe()
    assert res["idcode"] == "0x0362d093"
    assert res["dna"] is None


def test_openocd_drives_a_digilent_cable_when_openfpgaloader_is_absent(fake_root, monkeypatch):
    # openocd speaks to the FT2232 too, so an Arty is not left unread either.
    seen = {}

    def fake_sh_all(argv, **k):
        seen["argv"] = argv
        return "tap/device found: 0x0362d093 (mfg: 0x049 (Xilinx))\nRAWDNA=3A1578A440A14647\n"

    monkeypatch.setattr(fpga, "sh", lambda a, **k: (
        "" if "openFPGALoader" in a else "/usr/bin/openocd"))
    monkeypatch.setattr(fpga, "digilent_cables", lambda: [{"serial": "210319B301DE"}])
    monkeypatch.setattr(fpga, "sh_all", fake_sh_all)
    res = fpga.jtag_probe()
    assert res["cable"] == "digilent"
    assert res["dna"] == "0x00628502251ea85c"
    joined = " ".join(seen["argv"])
    assert "digilent-hs1.cfg" in joined
    assert "210319B301DE" in joined


# What GPIO_GET_CHIPINFO returned on the fleet, 2026-09-16.
PI3_CHIPS = [(0, "pinctrl-bcm2835"), (1, "raspberrypi-exp-gpio")]
PI4_CHIPS = [(0, "pinctrl-bcm2711"), (1, "raspberrypi-exp-gpio")]
PI5_CHIPS = [(11, "gpio-brcmstb@107d517c00"), (12, "gpio-brcmstb@107d517c20"),
             (13, "gpio-brcmstb@107d508500"), (14, "gpio-brcmstb@107d508520"),
             (15, "pinctrl-rp1")]


@pytest.mark.parametrize(("chips", "expected"), [
    (PI3_CHIPS, 0), (PI4_CHIPS, 0), (PI5_CHIPS, 15), ([(3, "some-other-gpio")], None)])
def test_the_header_chip_is_found_by_its_driver_label(chips, expected):
    assert fpga.jtag_header_gpiochip(chips) == expected


def _linuxgpiod_openocd(monkeypatch):
    """An openocd that has the linuxgpiod driver."""
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: "Info : Linux GPIOD")


@pytest.mark.parametrize(("model", "chips", "chip"), [
    ("Raspberry Pi 3 Model B Plus Rev 1.3", PI3_CHIPS, 0),
    ("Raspberry Pi 5 Model B Rev 1.1", PI5_CHIPS, 15),
])
def test_every_harness_pin_names_its_chip(fake_root, monkeypatch, model, chips, chip):
    """openocd 0.12 leaves a gpio given without -chip unassigned, and then
    refuses to scan with "Require tck, tms, tdi and tdo gpios". That shipped
    because every other openocd test mocks this function away whole; this one
    reads the commands it actually emits."""
    _w(fake_root, "/proc/device-tree/model", model + "\0")
    _linuxgpiod_openocd(monkeypatch)
    monkeypatch.setattr(fpga, "gpiochips", lambda: chips)
    cmds = fpga.openocd_adapter()
    for sig, pin in (("tck", 4), ("tms", 17), ("tdi", 27), ("tdo", 22)):
        assert f"catch {{adapter gpio {sig} -chip {chip} {pin}}}" in cmds
    # the explicit form comes after the deprecated one, so it is what sticks
    last_legacy = max(i for i, c in enumerate(cmds) if "linuxgpiod_" in c)
    first_modern = min(i for i, c in enumerate(cmds) if "adapter gpio" in c)
    assert last_legacy < first_modern


def test_a_pi5_whose_header_chip_cannot_be_found_is_not_guessed_at(fake_root, monkeypatch):
    """Anywhere else chip 0 is the header; on a Pi 5 it is something else,
    and driving the harness pins on the wrong controller is not a read."""
    _w(fake_root, "/proc/device-tree/model", "Raspberry Pi 5 Model B Rev 1.1\0")
    _linuxgpiod_openocd(monkeypatch)
    monkeypatch.setattr(fpga, "gpiochips", list)
    assert fpga.openocd_adapter() is None

    _w(fake_root, "/proc/device-tree/model", "Raspberry Pi 3 Model B Plus Rev 1.3\0")
    assert "catch {adapter gpio tck -chip 0 4}" in fpga.openocd_adapter()


def test_openocd_reads_the_chain_when_openfpgaloader_is_installed_but_cannot(
        fake_root, monkeypatch):
    """The sw1 rigs' openFPGALoader was built without libgpiod. It is
    installed, so the old fallback (only when absent) never fired, and it said
    why on stderr, which was discarded -- five NeTV2s vanished as raw ""."""
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15:
                        "/usr/bin/openFPGALoader" if args[:1] == ["which"] else "")
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: "error : libgpiod not found")
    monkeypatch.setattr(fpga, "openocd_probe", lambda serial=None, pins=None: {
        "idcode": "0x0362d093", "tool": "openocd", "dna": "0x0038a44663258854", "cable": "gpio"})
    res = fpga.jtag_probe()
    assert res["tool"] == "openocd"
    assert res["dna"] == "0x0038a44663258854"          # netv2-basil, pi-sw1-p10


# openFPGALoader --flash-info on pi3's Arty, verbatim (branch flash-info
# @7a11a6a); the same report test_core parses field by field.
FLASH_INFO = """JEDEC ID: 0x20ba18

SPI Flash information
JEDEC ID          : 0x20ba18 (manufacturer 0x20, type 0xba, capacity 0x18)
Manufacturer      : micron
Part              : N25Q128_3V
Size              : 16777216 Byte (16 MiB / 128 Mbit, database)
Unique ID         : 235351451900080037091015126b (opcode 0x9F, 112 bits)
Done
"""


def test_openfpgaloader_is_told_which_gpiochip_the_header_is(fake_root, monkeypatch):
    """A Pi 5 drives its header from the RP1, which the kernel registers as
    gpiochip15, and p48 has no gpiochip0 at all -- so openFPGALoader's
    default lands on nothing. openocd is already told the chip by label;
    this hands it the same answer."""
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "jtag_header_gpiochip", lambda chips: 15)
    monkeypatch.setattr(fpga, "gpiochips", lambda: [(15, "pinctrl-rp1")])
    seen = []

    def fake_all(args, timeout=15):
        seen.append(args)
        return "idcode 0x3631093"
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/openFPGALoader")
    monkeypatch.setattr(fpga, "sh_all", fake_all)
    fpga.jtag_probe(pins="10:9:11:8")
    assert seen, "openFPGALoader was never run"
    assert "-d" in seen[0]
    assert seen[0][seen[0].index("-d") + 1] == "/dev/gpiochip15"


def host_openfpgaloader(monkeypatch):
    """Pin the tool to the host's own copy, flash-capable.

    These tests stub sh_rc with one answer for every command, including
    `openFPGALoader --help`, which would otherwise read as "this build cannot
    read a flash" and send the probe off to fetch a static one. What they are
    about is the reading, not which binary does it.
    """
    monkeypatch.setattr(fpga, "openfpgaloader_tool", lambda download=True: {
        "argv": ["sudo", "openFPGALoader"], "source": "host", "flash_info": True})


def test_a_flash_report_reaches_the_summary(fake_root, monkeypatch):
    """The whole point of --flash-info: the part, the density and the flash's
    own unique id, on the record where a label can use them."""
    monkeypatch.setattr(fpga, "digilent_cables", lambda: [{"serial": "210319A43AD3"}])
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/openFPGALoader")
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: "idcode 0x362d093")
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (0, FLASH_INFO))
    host_openfpgaloader(monkeypatch)
    res = fpga.jtag_probe(want_flash=True)
    assert res["flash_jedec"] == "0x20ba18"
    assert res["flash"] == "micron N25Q128_3V"
    assert res["flash_uid"] == "235351451900080037091015126b"
    assert res["flash_uid_bits"] == 112
    assert res["flash_uid_state"] == "read"


@pytest.mark.parametrize(("idcode", "profile"), [
    ("0x362d093", "arty_a7_35t"),
    ("0x3631093", "arty_a7_100t"),
    ("0x13631093", "arty_a7_100t"),    # a later silicon revision of the 100T
    ("0x23631093", "arty_a7_100t"),    # one no string list had written into it
])
def test_the_arty_flash_profile_follows_the_die_not_the_spelling(fake_root, monkeypatch,
                                                                idcode, profile):
    """The profile names the part the spiOverJtag bridge is built for; loading
    the 35T bridge onto a 100T is how a flash read goes wrong. It used to match
    a list of idcode strings, so a revision not written into the list got the
    35T bridge."""
    monkeypatch.setattr(fpga, "digilent_cables", lambda: [{"serial": "210319B301DE"}])
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15:
                        f"idcode {idcode}\nfamily artix a7")
    seen = []

    def fake_sh(args, timeout=15):
        seen.append(args)
        if args[:1] == ["which"]:
            return "/usr/bin/openFPGALoader"
        return ""
    monkeypatch.setattr(fpga, "sh", fake_sh)
    # this build has no --flash-info, so the JEDEC-only read is what runs
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (1, "unknown option"))
    host_openfpgaloader(monkeypatch)
    fpga.jtag_probe(want_flash=True)
    flash = [a for a in seen if "-f" in a]
    assert flash
    assert flash[0][flash[0].index("-b") + 1] == profile


def _gpio_flash(monkeypatch, idcode, answer=(1, "Fail")):
    """A GPIO-harness host whose chain answers `idcode`; returns every argv
    the flash read ran and the probe's result."""
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "gpiochips", list)
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15:
                        "/usr/bin/openFPGALoader" if args[:1] == ["which"] else "")
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15:
                        f"idcode {idcode}\nfamily artix a7")
    ran = []
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (ran.append(args), answer)[1])
    host_openfpgaloader(monkeypatch)
    return ran, fpga.jtag_probe(want_flash=True)


@pytest.mark.parametrize(("idcode", "part"), [
    # the NeTV2 a7-100 and the Acorn CLE-101 alike (litex-boards)
    ("0x3631093", "xc7a100tfgg484"),
    ("0x13631093", "xc7a100tfgg484"),
    ("0x13636093", "xc7a200tfbg484"),     # the Acorn CLE-215 and CLE-215+
    # the NeTV2 a7-35 (litex-boards f593330): pi-sw1-p10..p18 and rpi3-netv2
    ("0x362d093", "xc7a35tfgg484"),
])
def test_a_gpio_harness_flash_read_names_the_package(fake_root, monkeypatch, idcode, part):
    """The bridge is built per die *and package*, and an idcode gives only the
    die. With neither a board profile nor a part, openFPGALoader stops with
    "Can't program SPI flash: missing device-package information" -- measured
    on rpi5-netv2's NeTV2, 2026-09-22, and the reason its flash was never read
    by this probe."""
    ran, _res = _gpio_flash(monkeypatch, idcode)
    (first, *_rest) = [a for a in ran if "--flash-info-json" in a]
    assert first[first.index("--fpga-part") + 1] == part


def test_a_die_with_no_known_package_is_not_flash_read_and_says_why(fake_root,
                                                                   monkeypatch):
    """pi-sw1-p38's Screamer is an XC7A75T, which openFPGALoader ships bridges
    for in five packages. Nothing here says which one, and a bridge for the
    wrong package drives the wrong pins, so no bridge is loaded at all."""
    ran, res = _gpio_flash(monkeypatch, "0x3632093")
    assert not [a for a in ran if "--flash-info-json" in a or "--flash-info" in a]
    assert res["flash_jedec"] is None
    assert "no package is known" in res["flash_error"]


def test_a_failed_flash_read_keeps_openfpgaloaders_reason(fake_root, monkeypatch):
    """A flash that was asked and did not answer used to leave nothing but
    `flash: null` in the document, so the refusal downstream could say only
    that it was never read."""
    _ran, res = _gpio_flash(monkeypatch, "0x3631093", answer=(
        1, "Detect flash:\nCan't program SPI flash: missing device-package "
           "information\nFail\n"))
    assert res["flash_jedec"] is None
    assert "missing device-package information" in res["flash_error"]


def test_a_ch347_is_found_among_the_usb_devices(fake_root):
    """pi-sw1-p38's JTAG: a WCH CH347, 1a86:55dd, "USB To UART+JTAG". Its
    serial is 0123456789 on every unit, so it is recorded and never keyed on."""
    for name, value in (("idVendor", "1a86"), ("idProduct", "55dd"),
                        ("manufacturer", "wch.cn"), ("product", "USB To UART+JTAG"),
                        ("serial", "0123456789")):
        _w(fake_root, f"/sys/bus/usb/devices/3-2/{name}", value + "\n")
    # a CH340 serial adapter from the same vendor is not a JTAG cable
    for name, value in (("idVendor", "1a86"), ("idProduct", "7523")):
        _w(fake_root, f"/sys/bus/usb/devices/3-3/{name}", value + "\n")
    assert [c["path"] for c in fpga.ch347_cables()] == ["3-2"]


def test_a_ch347_chain_is_driven_as_one_and_its_flash_left_alone(fake_root,
                                                                  monkeypatch):
    """The chain is read over the CH347. Its die comes in five packages
    openFPGALoader has bridges for and nothing here says which, so --flash
    loads no bridge and says why."""
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "ch347_cables", lambda: [{"path": "3-2"}])
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15:
                        "/usr/bin/openFPGALoader" if args[:1] == ["which"]
                        else '{"dna": "0x006425440bc8985c"}')
    ran = []
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: (
        ran.append(args), "idcode 0x3632093\nfamily artix a7 75t")[1])
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (ran.append(args), (1, ""))[1])
    host_openfpgaloader(monkeypatch)
    res = fpga.jtag_probe(want_flash=True)
    assert ran[0][ran[0].index("-c") + 1] == "ch347_jtag"
    assert res["cable"] == "ch347"
    assert res["dna"] == "0x006425440bc8985c"
    assert "pins" not in res
    assert not [a for a in ran if "--flash-info-json" in a]
    assert "no package is known" in res["flash_error"]


def _ch347_flash(monkeypatch, idcode, parts):
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "ch347_cables", lambda: [{"path": "3-2"}])
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15:
                        "/usr/bin/openFPGALoader" if args[:1] == ["which"]
                        else '{"dna": "0x006425440bc8985c"}')
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: f"idcode {idcode}")
    ran = []
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (ran.append(args), (1, ""))[1])
    host_openfpgaloader(monkeypatch)
    res = fpga.jtag_probe(want_flash=True, parts=parts)
    return [a for a in ran if "--flash-info-json" in a], res


def test_the_gateware_names_the_package_when_the_die_agrees(fake_root, monkeypatch):
    """pi-sw1-p38's gateware reports FPGA id 9, LeechCore's "Enigma X1", whose
    pcileech-fpga project is built for xc7a75tfgg484 -- and the chain reads
    an XC7A75T. With the two in agreement the bridge for that package is
    loaded; the flash's own bitstream header then says whether it was right."""
    parts = fpga.gateware_parts({"version": "4.14", "fpga_id": 9})
    (flash, *_rest), _res = _ch347_flash(monkeypatch, "0x3632093", parts)
    assert flash[flash.index("--fpga-part") + 1] == "xc7a75tfgg484"
    # ...but not for a die the gateware was not built for
    none, res = _ch347_flash(monkeypatch, "0x3631093", parts)
    assert none == []
    assert "no package is known" in res["flash_error"]


def test_a_card_on_pcie_is_taken_off_the_bus_for_its_flash_read(fake_root, monkeypatch):
    """A flash read replaces the running design, so a PCIe card's endpoint
    vanishes from under a live link -- which can upset the Pi 5's root port.
    The endpoint is removed before the bridge is loaded and the bus rescanned
    after, as the Acorn deployment and openfpgaloader-36 do by hand."""
    slot = "0001:01:00.0"
    dev = fake_root / "sys/bus/pci/devices" / slot
    dev.mkdir(parents=True, exist_ok=True)     # the fake Pi 5 tree has it already
    ran = []

    def sh(args, timeout=15):
        ran.append(args)
        if args[:1] == ["which"]:
            return "/usr/bin/openFPGALoader"
        if args[-1].endswith("/remove"):
            shutil.rmtree(dev)
        if args[-1].endswith("/rescan"):
            dev.mkdir()
        return '{"dna": "0x006425440bc8985c"}'
    monkeypatch.setattr(fpga, "sh", sh)
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "ch347_cables", lambda: [{"path": "3-2"}])
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: "idcode 0x3632093")
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (ran.append(args), (1, ""))[1])
    monkeypatch.setattr(fpga, "PCIE_SETTLE_S", 0)
    host_openfpgaloader(monkeypatch)
    res = fpga.jtag_probe(want_flash=True, parts={0x3632093: "xc7a75tfgg484"},
                          detach=[slot])
    order = [" ".join(a) for a in ran]
    remove = next(i for i, a in enumerate(order) if a.endswith(slot + "/remove"))
    flash = next(i for i, a in enumerate(order) if "--flash-info-json" in a)
    rescan = next(i for i, a in enumerate(order) if a.endswith("/rescan"))
    assert remove < flash < rescan
    assert res["pcie_detached"] == [slot]
    assert res["pcie_back"] is True
    # ...and a read that does not want the flash leaves the bus alone
    ran.clear()
    fpga.jtag_probe(want_flash=False, detach=[slot])
    assert not [a for a in ran if a[-1].endswith(("/remove", "/rescan"))]


# What `fpgas-verify --identify` prints for pi-sw2-p48's Acorn: a
# byte-identical copy of fpgas.online-test-designs' own golden document
# (tests/data/identity-v1-acorn-p48.json there), so a change of format on
# either side shows up here.
IDENTITY_P48 = Path(__file__).parent / "data" / "identity-v1-acorn-p48.json"


def _identity(**changes):
    doc = json.loads(IDENTITY_P48.read_text())
    doc["boards"][0].update(changes)
    for key in [k for k, v in doc["boards"][0].items() if v is None]:
        del doc["boards"][0][key]
    return doc


def test_the_golden_identity_document_is_read():
    read, why = fpga.identity_parse(IDENTITY_P48.read_text())
    assert why is None
    assert read == [{
        "bdf": "0001:01:00.0",
        "kind": "acorn", "dna": "0x0054b48664b04854", "idcode": "0x13636093",
        "soc_model": "cle-215+", "flash": "S25FL256S", "flash_source": "pcie",
        "flash_jedec": "0x010219", "flash_extended_id": "0x4d0180",
        "flash_uid": "edcbeececb2b2a88b04f914d2e46af90", "flash_uid_bits": 128,
        "flash_uid_state": "read"}]


def test_fpgas_verifys_own_fields_stay_in_the_evidence():
    """variant, build, flash_quad and the rest are fpgas-verify's: a board
    takes only FpgaBoard's fields, so the summary never meets a field the
    model refuses."""
    (read,), _ = fpga.identity_parse(IDENTITY_P48.read_text())
    assert set(read) - {"bdf"} <= set(fpga.IDENTITY_FIELDS)
    assert set(fpga.IDENTITY_FIELDS) <= {f.name for f in dataclasses.fields(FpgaBoard)}


@pytest.mark.parametrize(("doc", "because"), [
    (_identity(dna=None, dna_error="BAR0 could not be read"),
     "acorn: dna_error: BAR0 could not be read"),
    (dict(_identity(), boards=[]), "no board found"),
    (dict(_identity(), identity_version=2), "identity_version 2, and this reads 1"),
    (dict(_identity(), identity_version=True), "identity_version True, and this reads 1"),
    (dict(_identity(), identity_version=1.0), "identity_version 1.0, and this reads 1"),
    (dict(_identity(), schema="fpgas-verify/report"), "something other than"),
])
def test_what_fpgas_verify_could_not_read_says_why(doc, because):
    _, why = fpga.identity_parse(json.dumps(doc))
    assert because in why


def test_a_document_of_another_version_is_not_read():
    read, _ = fpga.identity_parse(json.dumps(dict(_identity(), identity_version=2)))
    assert read == []


def test_output_that_is_not_the_tools_document_is_not_read():
    read, why = fpga.identity_parse("sudo: fpgas-verify: command not found")
    assert read == []
    assert "command not found" in why


def _acorn_collect(fake_root, monkeypatch, identify, chain="idcode 0x3636093"):
    """collect_fpga(--jtag --flash) on a Pi 5 with an Acorn on PCIe and on
    the GPIO harness, fpgas-verify answering `--identify` with `identify`
    (None: not installed) and the chain answering --detect with `chain`."""
    slot = "0001:01:00.0"
    dev = fake_root / "sys/bus/pci/devices" / slot
    dev.mkdir(parents=True, exist_ok=True)
    ran = []

    def sh(args, timeout=15):
        ran.append(args)
        if args == ["which", "fpgas-verify"]:
            return "/usr/bin/fpgas-verify" if identify is not None else ""
        if args[:1] == ["which"]:
            return "/usr/bin/openFPGALoader"
        if args[-1].endswith("/remove"):
            shutil.rmtree(dev)
        if args[-1].endswith("/rescan"):
            dev.mkdir()
        return '{"dna": "0x0054b48664b04854"}'

    def sh_split(args, timeout=15):
        ran.append(args)
        return (json.dumps(identify), "", False)
    monkeypatch.setattr(fpga, "sh", sh)
    monkeypatch.setattr(fpga, "sh_split_timed", sh_split)
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "ch347_cables", list)
    monkeypatch.setattr(fpga, "gpiochips", list)
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: chain)
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (ran.append(args), (1, ""))[1])
    # the harness's openocd fallback, for a chain openFPGALoader cannot read
    monkeypatch.setattr(fpga, "openocd_probe", lambda serial=None, pins=None: None)
    monkeypatch.setattr(fpga, "PCIE_SETTLE_S", 0)
    monkeypatch.setattr(fpga.os, "geteuid", lambda: 1000)
    host_openfpgaloader(monkeypatch)
    f = fpga.collect_fpga(jtag=True, flash=True, pins="10:9:11:8")
    (board,) = [b for b in f["boards"] if b.get("slot") == slot]
    return f, board, [" ".join(a) for a in ran]


def test_an_acorns_flash_is_asked_of_fpgas_verify_before_any_bridge_is_loaded(fake_root,
                                                                              monkeypatch):
    """A JTAG flash read replaces the design the Acorn is running, which may
    be someone's session; its SoC can read the same flash without that."""
    f, board, ran = _acorn_collect(fake_root, monkeypatch, _identity())
    assert "sudo -n fpgas-verify --identify" in ran
    assert not [a for a in ran if "--flash-info-json" in a or a.endswith("/remove")]
    assert board["flash_source"] == "pcie"
    assert board["flash_uid"] == "edcbeececb2b2a88b04f914d2e46af90"
    assert board["flash_jedec"] == "0x010219"
    # bytes 4-6, which the old call dropped, name the part exactly
    assert board["flash_extended_id"] == "0x4d0180"
    # fpgas-verify's die and DNA win over the chain's
    assert board["idcode"] == "0x13636093"
    assert board["dna"] == "0x0054b48664b04854"
    assert board["soc_model"] == "cle-215+"
    (entry,) = [e for e in f["summary"] if e["kind"] == "acorn"]
    assert entry["flash_source"] == "pcie"
    assert entry["flash_extended_id"] == "0x4d0180"
    assert f["fpgas_verify"]["error"] is None


def test_a_board_fpgas_verify_read_whole_is_not_read_over_jtag(fake_root, monkeypatch):
    """Its DNA, IDCODE and flash came from fpgas-verify, so even --jtag
    --flash leaves the chain alone."""
    f, board, ran = _acorn_collect(fake_root, monkeypatch, _identity())
    assert f["jtag"] is None
    assert not [a for a in ran if "openFPGALoader" in a]
    assert board["dna"] == "0x0054b48664b04854"


def test_a_dna_fpgas_verify_did_not_read_sends_it_to_the_chain(fake_root, monkeypatch):
    f, board, _ = _acorn_collect(fake_root, monkeypatch, _identity(dna=None))
    assert f["jtag"]["idcode"] == "0x3636093"
    assert board["dna"] == "0x0054b48664b04854"         # the chain's
    assert board["flash_source"] == "pcie"              # and fpgas-verify's flash


def _merged(boards, *readings):
    return fpga.merge_identity(boards, list(readings))


def test_an_arty_is_matched_by_its_ft2232_serial():
    artys = [{"kind": "arty", "serial": "210319A8B4C1", "how": "a"},
             {"kind": "arty", "serial": "210319B301DE", "how": "b"}]
    _merged(artys, {"kind": "arty", "serial": "210319B301DE", "idcode": "0x0362d093"})
    assert "idcode" not in artys[0]
    assert artys[1]["idcode"] == "0x0362d093"
    assert artys[1]["how"] == "b; fpgas-verify --identify"


def test_a_netv2_on_its_harness_is_the_one_chain_there():
    boards = [{"kind": "jtag", "idcode": "0x3631093", "how": "GPIO JTAG"}]
    _merged(boards, {"kind": "netv2", "idcode": "0x13631093", "dna": "0x00742c4e63b9085c"})
    assert boards == [{"kind": "netv2", "idcode": "0x13631093", "dna": "0x00742c4e63b9085c",
                       "dna_sources": ["fpgas-verify"],
                       "how": "GPIO JTAG; fpgas-verify --identify"}]


def test_a_board_nothing_here_found_is_added_as_fpgas_verify_described_it():
    boards = []
    _merged(boards, {"kind": "netv2", "idcode": "0x13631093"})
    assert boards == [{"kind": "netv2", "idcode": "0x13631093",
                       "how": "fpgas-verify --identify"}]


def test_two_boards_of_a_kind_with_nothing_to_tell_them_apart_are_not_guessed_at():
    """Put on neither, and not added as a third: listed as unplaced."""
    boards = [{"kind": "netv2", "how": "a"}, {"kind": "netv2", "how": "b"}]
    reading = {"kind": "netv2", "dna": "0x00742c4e63b9085c"}
    assert _merged(boards, reading) == [dict(reading, unplaced_because=fpga.AMBIGUOUS)]
    assert [b.get("dna") for b in boards] == [None, None]


def test_a_netv2_on_pcie_is_the_board_fpgas_verify_found_by_jtag():
    """fpgas-verify finds a NeTV2 by its JTAG scan and gives no slot; the
    Pi lists it on PCIe. One board, not two."""
    boards = [{"kind": "netv2", "slot": "0000:01:00.0", "how": "PCIe 10ee:7024"}]
    _merged(boards, {"kind": "netv2", "idcode": "0x13631093", "dna": "0x00742c4e63b9085c"})
    assert len(boards) == 1
    assert boards[0]["dna"] == "0x00742c4e63b9085c"


def test_a_board_of_another_die_is_not_the_one_nor_a_second_board():
    """Put on none, and not added: it is listed with why."""
    boards = [{"kind": "netv2", "idcode": "0x3636093", "how": "a"}]
    reading = {"kind": "netv2", "idcode": "0x13631093"}
    assert _merged(boards, reading) == [dict(reading, unplaced_because=fpga.OTHER_DIE)]
    assert boards == [{"kind": "netv2", "idcode": "0x3636093", "how": "a"}]


def test_a_dna_the_board_has_is_checked_not_overwritten():
    boards = [{"kind": "netv2", "dna": "0x00742c4e63b9085c", "dna_sources": ["jtag"],
               "how": "a"}]
    _merged(boards, {"kind": "netv2", "dna": "0x742c4e63b9085c"})
    assert boards[0]["dna"] == "0x00742c4e63b9085c"
    assert boards[0]["dna_sources"] == ["fpgas-verify", "jtag"]
    assert boards[0]["dna_agree"] is True


def test_dnas_that_disagree_are_recorded_and_neither_kept():
    """A wrong match, or a wrong read: there is no telling which, so the
    label has no DNA rather than an arbitrary one."""
    boards = [{"kind": "netv2", "dna": "0x00742c4e63b9085c", "dna_sources": ["jtag"],
               "how": "a"}]
    _merged(boards, {"kind": "netv2", "dna": "0x0054b48664b04854"})
    assert boards[0]["dna"] is None
    assert boards[0]["dna_agree"] is False
    assert boards[0]["dna_conflict"] == {"fpgas-verify": "0x0054b48664b04854",
                                         "jtag": "0x00742c4e63b9085c"}


def test_a_dna_merge_soc_left_in_conflict_stays_in_conflict():
    boards = [{"kind": "acorn", "slot": "0001:01:00.0", "dna": None, "dna_agree": False,
               "dna_conflict": {"jtag": "0x1", "pcie": "0x2"}, "how": "a"}]
    _merged(boards, {"kind": "acorn", "bdf": "0001:01:00.0", "dna": "0x0054b48664b04854"})
    assert boards[0]["dna"] is None
    assert boards[0]["dna_conflict"]["fpgas-verify"] == "0x0054b48664b04854"


def test_a_field_from_the_boot_report_never_beats_a_live_read():
    boards = [{"kind": "arty", "serial": "210319B301DE", "flash_jedec": "0x20ba18",
               "how": "a"}]
    _merged(boards, {"kind": "arty", "serial": "210319B301DE", "flash_jedec": "0xc22017",
                     "flash_uid_state": "read", "flash_uid": "ab",
                     "from_report": ["flash_jedec", "flash_uid_state", "flash_uid"]})
    b = boards[0]
    assert b["flash_jedec"] == "0x20ba18"
    assert b["report_conflict"] == {"flash_jedec": {"live": "0x20ba18", "report": "0xc22017"}}
    assert b["from_report"] == ["flash_uid_state", "flash_uid"]   # the jedec stood
    assert b["flash_uid"] == "ab"                    # nothing live disagreed


def test_a_report_never_beats_a_live_flash_read_whatever_its_type():
    """p47: the chain read an S25FL128S over JTAG; the report said
    S25FL127S over spioverjtag. None of that is hex, and all of it was
    once compared as equal and overwritten."""
    boards = [{"kind": "arty", "serial": "210319B301DE", "flash": "Spansion S25FL128S",
               "flash_source": "jtag", "flash_uid_state": "read", "flash_jedec": "0x012018",
               "how": "a"}]
    _merged(boards, {"kind": "arty", "serial": "210319B301DE", "flash": "S25FL127S",
                     "flash_source": "spioverjtag", "flash_uid_state": "read",
                     "flash_jedec": "0x12018",
                     "from_report": ["flash", "flash_source", "flash_uid_state",
                                     "flash_jedec"]})
    b = boards[0]
    assert (b["flash"], b["flash_source"], b["flash_jedec"]) == (
        "Spansion S25FL128S", "jtag", "0x012018")
    assert b["report_conflict"] == {
        "flash": {"live": "Spansion S25FL128S", "report": "S25FL127S"},
        "flash_source": {"live": "jtag", "report": "spioverjtag"}}


def test_from_report_survives_the_parse():
    doc = _identity(from_report=["flash_jedec", "flash_uid", "variant"])
    (read,), _ = fpga.identity_parse(json.dumps(doc))
    assert read["from_report"] == ["flash_jedec", "flash_uid"]


def _arty_collect(fake_root, monkeypatch, reading):
    shutil.rmtree(fake_root / "sys/bus/pci/devices/0001:01:00.0")
    wanted = []
    monkeypatch.setattr(fpga, "ftdi_devices", lambda: [
        {"id": "0403:6010", "manufacturer": "Digilent", "serial": "210319B301DE",
         "path": "1-1"}])
    monkeypatch.setattr(fpga, "identity_probe", lambda boards=1: {"read": [reading], "error": None})
    monkeypatch.setattr(fpga, "jtag_probe", lambda want_flash=False, *a, **k: (
        wanted.append(want_flash), {"idcode": "0x362d093", "dna": "0x00628502251ea85c",
                                    "cable": "digilent"})[1])
    fpga.collect_fpga(jtag=True, flash=True)
    return wanted


def test_an_arty_whose_flash_fpgas_verify_gave_gets_no_bridge(fake_root, monkeypatch):
    """Its DNA still comes from the chain, but the flash it has is not read
    again: that read loads a bridge in place of the running design."""
    wanted = _arty_collect(fake_root, monkeypatch, {
        "kind": "arty", "serial": "210319B301DE", "idcode": "0x0362d093",
        "flash_jedec": "0x20ba18", "flash_uid_state": "read", "flash_uid": "ab"})
    assert wanted == [False]


def test_an_arty_whose_flash_fpgas_verify_did_not_give_is_read(fake_root, monkeypatch):
    wanted = _arty_collect(fake_root, monkeypatch, {
        "kind": "arty", "serial": "210319B301DE", "idcode": "0x0362d093"})
    assert wanted == [True]


def test_a_reading_nowhere_to_put_is_listed_in_the_evidence(fake_root, monkeypatch):
    monkeypatch.setattr(fpga, "fpga_verdict", lambda f: [
        {"kind": "netv2", "how": "a"}, {"kind": "netv2", "how": "b"}])
    monkeypatch.setattr(fpga, "identity_probe", lambda boards=1: {
        "read": [{"kind": "netv2", "dna": "0x1"}], "error": None})
    f = fpga.collect_fpga()
    assert f["fpgas_verify"]["unplaced"] == [
        {"kind": "netv2", "dna": "0x1", "unplaced_because": fpga.AMBIGUOUS}]


def test_tiny_tapeout_and_fomu_boards_get_no_fpga_label():
    doc = dict(_identity(), boards=[
        {"board": "tt", "kind": "tt", "serial": "E6614C311B7A7A37"},
        {"board": "fomu", "kind": "fomu", "serial": "fomu-1"}])
    read, why = fpga.identity_parse(json.dumps(doc))
    assert read == []
    assert why is None


def test_fpgas_verify_is_asked_about_an_arty_on_usb(fake_root, monkeypatch):
    shutil.rmtree(fake_root / "sys/bus/pci/devices/0001:01:00.0")
    asked = []
    monkeypatch.setattr(fpga, "ftdi_devices", lambda: [
        {"id": "0403:6010", "manufacturer": "Digilent", "serial": "210319B301DE",
         "path": "1-1"}])
    monkeypatch.setattr(fpga, "identity_probe", lambda boards=1: asked.append(1) or {
        "read": [{"kind": "arty", "serial": "210319B301DE", "idcode": "0x0362d093"}],
        "error": None})
    f = fpga.collect_fpga()
    assert asked
    (arty,) = [b for b in f["boards"] if b["kind"] == "arty"]
    assert arty["idcode"] == "0x0362d093"


# --- inside an outer fpgas-verify (contract 5) -------------------------------

def _identify_argv(monkeypatch, euid, env):
    ran = []

    def run(args, timeout=15):
        ran.append(args)
        return IDENTITY_P48.read_text(), "", False
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/fpgas-verify")
    monkeypatch.setattr(fpga, "sh_split_timed", run)
    monkeypatch.setattr(fpga.os, "geteuid", lambda: euid)
    if env:
        monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", env)
    else:
        monkeypatch.delenv("FPGAS_VERIFY_IDENTITY", raising=False)
    fpga.identity_probe()
    return ran


def test_sudo_keeps_the_nested_marker(monkeypatch):
    """sudo resets the environment, so the marker is kept by name: without
    it the inner fpgas-verify would read the board the outer one holds."""
    assert _identify_argv(monkeypatch, 1000, "/run/fpgas-online/identity-7.json") == [
        ["sudo", "-n", "--preserve-env=FPGAS_VERIFY_IDENTITY", "fpgas-verify", "--identify"]]


def test_without_the_marker_sudo_is_plain(monkeypatch):
    assert _identify_argv(monkeypatch, 1000, None) == [
        ["sudo", "-n", "fpgas-verify", "--identify"]]


def test_as_root_the_environment_is_simply_inherited(monkeypatch):
    assert _identify_argv(monkeypatch, 0, "/run/fpgas-online/identity-7.json") == [
        ["fpgas-verify", "--identify"]]


def test_nested_nothing_is_sent_to_any_fpga(fake_root, monkeypatch):
    """Every active read is refused, whatever was asked for; what the boards
    are comes from the identity the outer run read."""
    monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", "/run/fpgas-online/identity-7.json")
    for name in ("jtag_probe", "soc_probe", "pcileech_probe", "cynthion_offline_probe"):
        monkeypatch.setattr(fpga, name, lambda *a, _n=name, **k: pytest.fail(_n + " ran"))
    monkeypatch.setattr(fpga, "identity_probe", lambda boards=1: {
        "read": fpga.identity_parse(IDENTITY_P48.read_text())[0], "error": None})
    f = fpga.collect_fpga(jtag=True, flash=True, force_offline=True, soc=True)
    assert f["jtag"] is None
    (board,) = [b for b in f["boards"] if b["kind"] == "acorn"]
    assert board["dna"] == "0x0054b48664b04854"
    assert board["flash_uid"] == "edcbeececb2b2a88b04f914d2e46af90"


def test_nested_fpgas_verify_is_asked_even_with_nothing_on_pcie(fake_root, monkeypatch):
    shutil.rmtree(fake_root / "sys/bus/pci/devices/0001:01:00.0")
    monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", "/run/fpgas-online/identity-7.json")
    asked = []
    monkeypatch.setattr(fpga, "identity_probe", lambda boards=1: asked.append(1) or {
        "read": [], "error": "no board found"})
    fpga.collect_fpga()
    assert asked


def test_as_root_fpgas_verify_is_run_without_sudo(fake_root, monkeypatch):
    def run(args, timeout=15):
        ran.append(args)
        return (IDENTITY_P48.read_text(), "", False)
    ran = []
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/fpgas-verify")
    monkeypatch.setattr(fpga, "sh_split_timed", run)
    monkeypatch.setattr(fpga.os, "geteuid", lambda: 0)
    assert fpga.identity_probe()["read"]
    assert ran == [["fpgas-verify", "--identify"]]


def test_an_acorns_flash_is_read_by_fpgas_verify_when_its_chain_does_not_answer(
        fake_root, monkeypatch):
    """pi-sw2-p48, 2026-09-25: its SoC read the flash while its harness gave
    "TDO is stuck at 0". The PCIe read needs no chain, and it is not skipped
    when there is none."""
    f, board, ran = _acorn_collect(fake_root, monkeypatch, _identity(dna=None),
                                   chain="JTAG init failed with: TDO is stuck at 0")
    assert f["jtag"]["idcode"] is None
    assert not [a for a in ran if "--flash-info-json" in a or a.endswith("/remove")]
    assert board["flash_source"] == "pcie"
    assert board["flash_uid"] == "edcbeececb2b2a88b04f914d2e46af90"


def test_fpgas_verify_is_not_run_where_no_fpga_is_on_pcie(fake_root, monkeypatch):
    shutil.rmtree(fake_root / "sys/bus/pci/devices/0001:01:00.0")
    ran = []
    # installed, so only the absence of an FPGA keeps it from running
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/" + args[-1])
    monkeypatch.setattr(fpga, "sh_split_timed",
                        lambda args, timeout=15: (ran.append(args), ("", "", False))[1])
    fpga.collect_fpga(flash=True)
    assert ran == []


def test_without_fpgas_verify_nothing_is_asked_and_nothing_changes(fake_root, monkeypatch):
    f, board, ran = _acorn_collect(fake_root, monkeypatch, None)
    assert f["fpgas_verify"] is None
    assert not [a for a in ran if "fpgas-verify --identify" in a]
    assert board["flash_source"] == "jtag"


def test_an_acorn_fpgas_verify_could_not_read_falls_back_to_jtag(fake_root, monkeypatch):
    doc = _identity(flash_uid=None, flash_uid_state=None, flash_jedec=None,
                    flash_error="the flash did not answer")
    f, board, ran = _acorn_collect(fake_root, monkeypatch, doc)
    assert [a for a in ran if "--flash-info-json" in a]
    assert board["flash_source"] == "jtag"
    assert "flash_error: the flash did not answer" in f["fpgas_verify"]["error"]


def test_the_flash_source_reaches_the_summary():
    (entry,) = fpga.fpga_summary([{"kind": "acorn", "flash_source": "pcie"}])
    assert entry["flash_source"] == "pcie"


def test_a_card_comes_back_from_the_rescan_decoding_as_it_was(fake_root, monkeypatch):
    """A rescanned endpoint comes back with memory decoding off, and with no
    driver bound nothing turns it on again: pi-sw2-p48's Acorn read "Control:
    I/O- Mem- BusMaster-", BAR0 "[disabled]", after its flash read on
    2026-09-22, and every SoC read after that answered all ones. So the
    command register is read before the card is removed and written back
    once it is on the bus again."""
    slot = "0001:01:00.0"
    dev = fake_root / "sys/bus/pci/devices" / slot
    dev.mkdir(parents=True, exist_ok=True)
    # Mem+ BusMaster+ in the command register at offset 4, little-endian
    (dev / "config").write_bytes(b"\xee\x10\x21\x70\x06\x00" + bytes(58))
    ran = []

    def sh(args, timeout=15):
        ran.append(args)
        if args[-1].endswith("/remove"):
            shutil.rmtree(dev)
        if args[-1].endswith("/rescan"):
            dev.mkdir()
        return ""
    monkeypatch.setattr(fpga, "sh", sh)
    monkeypatch.setattr(fpga, "PCIE_SETTLE_S", 0)
    saved = {}
    assert fpga.pcie_detach([slot], saved) == [slot]
    assert saved == {slot: 0x0006}
    assert fpga.pcie_rescan([slot], restore=saved) is True
    assert ["sudo", "setpci", "-s", slot, "COMMAND=0006"] in ran


def test_only_an_fpga_endpoint_is_taken_off_the_bus():
    """The Pi 5's own RP1 is a PCIe endpoint too, and removing it would take
    the header, Ethernet and USB with it."""
    pcie = [{"slot": "0001:01:00.0", "id": "10ee:0666"},
            {"slot": "0002:01:00.0", "id": "1de4:0001"},
            {"slot": "0001:02:00.0", "id": "1e24:021f"}]
    assert fpga.fpga_endpoints(pcie) == ["0001:01:00.0", "0001:02:00.0"]


def test_a_chain_neither_tool_can_read_says_why_twice(fake_root, monkeypatch):
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15:
                        "/usr/bin/openFPGALoader" if args[:1] == ["which"] else "")
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15: "error : libgpiod not found")
    monkeypatch.setattr(fpga, "openocd_probe", lambda serial=None, pins=None: {
        "idcode": None, "tool": "openocd", "raw": "scan chain interrogation failed: all zeroes"})
    res = fpga.jtag_probe()
    assert res["idcode"] is None
    assert "libgpiod not found" in res["raw"]
    assert "all zeroes" in res["openocd"]


def test_openocd_reading_a_chain_keeps_openfpgaloaders_reason(fake_root, monkeypatch):
    """Where openFPGALoader cannot read the chain but openocd can, the reading
    is openocd's -- and openFPGALoader's last words are what say why the flash
    is missing from it. rpi3-netv2 (kernel 4.14, Raspbian stretch) answers the
    static build with "Assertion failed: request (line-request.c: ...)":
    libgpiod v2 needs the GPIO uAPI v2 added in Linux 5.10. Without this the
    document said only `tool: openocd` and nothing about the flash."""
    monkeypatch.setattr(fpga, "digilent_cables", list)
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "")
    monkeypatch.setattr(fpga, "sh_all", lambda args, timeout=15:
                        "empty\nAssertion failed: request (line-request.c: "
                        "gpiod_line_request_set_values_subset: 199)")
    monkeypatch.setattr(fpga, "openocd_probe", lambda serial=None, pins=None: {
        "idcode": "0x0362d093", "tool": "openocd", "dna": "0x0058a44663258854",
        "cable": "gpio"})
    # the fetched static build, as on a host with no openFPGALoader of its own
    monkeypatch.setattr(fpga, "openfpgaloader_tool", lambda download=True: {
        "argv": ["sudo", "/home/pi/.cache/rpi-hwid/openfpgaloader/x/bin/openFPGALoader"],
        "source": "openFPGALoader-1.1.1-linux-armv7.tar.gz", "flash_info": True})
    res = fpga.jtag_probe(want_flash=True)
    assert res["tool"] == "openocd"
    assert res["dna"] == "0x0058a44663258854"
    assert "Assertion failed" in res["flash_error"]
    assert res["flash_jedec"] is None


def test_peripheral_base_follows_the_board(fake_root, monkeypatch, tmp_path):
    for model, base in [("Raspberry Pi 4 Model B Rev 1.4", "0xFE000000"),
                        ("Raspberry Pi 3 Model B Plus Rev 1.3", "0x3F000000"),
                        ("Raspberry Pi Model B Rev 2", "0x20000000")]:
        _w(tmp_path, "/proc/device-tree/model", model)
        monkeypatch.setattr(fpga, "ROOT", str(tmp_path))
        assert fpga.peripheral_base() == base


def _cynthion(root, path="1-1.4", pid="615b", serial="267125df30c460de",
              bcd="0104", product="USB Analyzer", subclasses=("10", "00")):
    """A Cynthion in a fake sysfs, as rpi5-netv2's reads on 2026-09-21."""
    dev = f"/sys/bus/usb/devices/{path}"
    for name, value in (("idVendor", "1d50"), ("idProduct", pid),
                        ("manufacturer", "Cynthion Project"), ("product", product),
                        ("serial", serial), ("bcdDevice", bcd), ("speed", "480")):
        _w(root, f"{dev}/{name}", value + "\n")
    for number, subclass in enumerate(subclasses):
        iface = f"{dev}/{path}:1.{number}"
        _w(root, f"{iface}/bInterfaceNumber", f"{number:02d}\n")
        _w(root, f"{iface}/bInterfaceClass", "ff\n")
        _w(root, f"{iface}/bInterfaceSubClass", subclass + "\n")
    return root


def test_cynthion_devices_reads_the_descriptors_a_label_needs(fake_root):
    _cynthion(fake_root)
    (dev,) = fpga.cynthion_devices()
    assert dev["path"] == "1-1.4"
    assert dev["id"] == "1d50:615b"
    assert dev["serial"] == "267125df30c460de"
    assert dev["bcd_device"] == "0104"
    assert dev["product"] == "USB Analyzer"
    # the subclasses are what tell the gateware apart, so they must survive
    assert dev["subclasses"] == ["10", "00"]


def test_cynthion_devices_ignores_other_usb_devices(fake_root):
    # the Genesys hub the real board sits behind, and the ASIX dongle
    for path, vid, pid in (("1-1", "05e3", "0610"), ("2-1.2", "0b95", "1790")):
        for name, value in (("idVendor", vid), ("idProduct", pid)):
            _w(fake_root, f"/sys/bus/usb/devices/{path}/{name}", value + "\n")
    assert fpga.cynthion_devices() == []


def test_merge_fpga_into_probe_document(fake_root):
    d = probe.collect()
    d["verdict"] = probe.verdict(d)
    fpga.merge_fpga(d, fpga.collect_fpga())
    assert d["verdict"]["summary"]["fpga"] == [{"kind": "acorn"}]
    assert d["fpga"]["pcie"]


def test_hat_firmware_dir_and_id_bus(fake_root, monkeypatch):
    for k, v in (("vendor", "Digilent"), ("product", "Pmod HAT Adaptor"),
                 ("product_id", "0x0001"), ("product_ver", "0x0001"),
                 ("uuid", "6bcd3833-3d1d-4b3e-9ab1-945c71845f3a")):
        _w(fake_root, "/proc/device-tree/hat/" + k, v + "\0")
    _w(fake_root, "/dev/i2c-1", "")
    _w(fake_root, "/dev/i2c-0", "")

    def fake_sh(args, timeout=15):
        if args == ["vcgencmd", "get_throttled"]:
            return "throttled=0x10000"
        return ""
    monkeypatch.setattr(probe, "sh", fake_sh)
    # The I2C seam: a Pi's user bus is 1, and the Waveshare PoE HAT (B)'s
    # two chips answer there. On the ID bus (0) a second HAT's EEPROM answers
    # at 0x52, which the firmware does not read: the firmware's own (0x50)
    # is named from /proc/device-tree/hat.
    monkeypatch.setattr(probe, "i2c_scan", lambda bus, **kw: ["20", "3c"] if bus == 1 else [])
    monkeypatch.setattr(probe, "eeprom_read", lambda bus, addr, length=256:
                        WAVESHARE_BLOB if (bus, addr) == (0, 0x52) else None)
    d = probe.collect()
    assert d["hat_fw"]["product"] == "Pmod HAT Adaptor"
    assert list(d["hat_eeproms"]) == ["0x52"]
    assert d["header_i2c"] == ["20", "3c"]
    assert d["undervoltage_since_boot"] is True
    v = probe.verdict(d)
    assert "Digilent Pmod HAT Adaptor" in v["summary"]["header"]
    assert "Waveshare PoE M.2 HAT+ (B)" in v["summary"]["header"]
    assert "Waveshare PoE HAT (B)" in v["summary"]["header"]
    assert v["summary"]["hat_uuid"] == "6bcd3833-3d1d-4b3e-9ab1-945c71845f3a"


def _commands(monkeypatch, fake):
    """`fake` answers every command the probe runs, the checked ones too."""
    monkeypatch.setattr(probe, "sh", fake)
    monkeypatch.setattr(probe, "sh_checked", fake)


class Recorder:
    """Every command the probe runs, recorded and answered as a Pi with
    nothing to say would; vcgencmd's throttle flags as clear."""

    def __init__(self):
        self.calls = []

    def __call__(self, args, timeout=15):
        self.calls.append(list(args))
        return "throttled=0x0" if list(args) == ["vcgencmd", "get_throttled"] else ""

    def bus_work(self):
        """Any command that would change the kernel for a header bus."""
        return [c for c in self.calls if "dtparam" in c or "modprobe" in c]


def _user_bus_lines(monkeypatch, *devices):
    """The header's user bus as GPIO lines with `devices` (addresses) on
    it, each answering a one-byte read; the ID bus bare."""
    seen = []

    def open_lines(chip, bus):
        seen.append(bus.role)
        if bus.role == "user":
            return SimBus([SimEeprom(a, b"\x5a") for a in devices])
        return SimBus()
    monkeypatch.setattr(probe, "open_lines", open_lines)
    return seen


# --- the user bus, read as it was found (mithro/rpi-hwid issue #91) -----------
#
# The probe used to bring an off user bus up with `dtparam i2c_arm=on` (after
# `modprobe i2c-dev`) and take it out again. On a Pi 5 (2026-10-17) that left
# GPIO2/3 GPIO inputs where they had had no function, the pads' drive at 12 mA
# and the i2c_designware modules loaded -- and exited 0. Now the user bus is
# read as the ID bus is: through /dev/i2c-1 where it is there, and otherwise
# by driving GPIO2/3 itself, with no command run to do it.


def test_a_user_bus_that_is_off_is_read_through_its_gpio_lines(fake_root, monkeypatch):
    """Most of the fleet leaves the header's user bus disabled, and a HAT
    known only by the devices it puts there is invisible without it. So the
    probe reads GPIO2/3 itself -- and changes nothing in the kernel to do
    it."""
    (fake_root / "dev/i2c-1").unlink()               # the user bus is off
    rec = Recorder()
    _commands(monkeypatch, rec)
    seen = _user_bus_lines(monkeypatch, 0x20, 0x3C)
    monkeypatch.setattr(probe, "i2c_scan", lambda *a, **kw: pytest.fail("/dev/i2c-N scanned"))

    d = probe.collect()
    assert d["header_i2c"] == ["20", "3c"], "the HAT's two chips, on a bus that was off"
    assert d["header_buses_read"] == {"id": True, "user": True}
    assert seen == ["id", "user"]
    assert rec.bus_work() == [], "no dtparam, no modprobe"
    assert not (fake_root / "dev/i2c-1").exists(), "left as it was found"
    assert "Waveshare PoE HAT (B)" in probe.verdict(d)["summary"]["header"]


def test_collect_with_the_user_bus_runs_no_dtparam_or_modprobe(fake_root, monkeypatch):
    """With the bus off, with it on, and with its adapter's node still
    coming: nothing is applied, loaded, removed or unloaded."""
    rec = Recorder()
    _commands(monkeypatch, rec)
    monkeypatch.setattr(probe, "i2c_scan", lambda bus, **kw: [])
    for off in (False, True):
        if off:
            (fake_root / "dev/i2c-1").unlink()
        d = probe.collect(user_bus=True)
        assert d["header_buses_read"] == {"id": True, "user": True}
    assert rec.bus_work() == []
    assert all(c[0] != "sudo" or "pmic_read_adc" in c for c in rec.calls), rec.calls
    for buses in probe.HEADER_BUSES.values():
        assert not any(key.startswith("enable") for key in buses)
    assert probe.HEADER_BUSES["rpi"]["user_gpio"] == (2, 3)
    assert not hasattr(probe, "apply_dtparam")
    assert not hasattr(probe, "open_bus")


def zero_bonnet_tree(root):
    """rpiz-4 as read on 2026-09-26: a Zero W wearing Waveshare's
    PoE-ETH-USB-HUB-HAT, whose RTL8152 sits on port 4 of the bonnet's
    1a40:0101 hub, with neither header bus enabled in its config.txt."""
    _w(root, "/proc/device-tree/model", "Raspberry Pi Zero W Rev 1.1\0")
    _w(root, "/proc/device-tree/compatible", "raspberrypi,model-zero-w\0brcm,bcm2835\0")
    _w(root, "/proc/device-tree/serial-number", "00000000162f616c\0")
    _w(root, "/proc/meminfo", "MemTotal:         437132 kB\n")
    _w(root, "/proc/cpuinfo", "processor\t: 0\nRevision\t: 9000c1\n"
                              "Serial\t\t: 00000000162f616c\n")
    for dev, vidpid in (("usb1", "1d6b:0002"), ("1-1", "1a40:0101"), ("1-1.4", "0bda:8152")):
        vid, pid = vidpid.split(":")
        _w(root, f"/sys/bus/usb/devices/{dev}/idVendor", vid + "\n")
        _w(root, f"/sys/bus/usb/devices/{dev}/idProduct", pid + "\n")
    _iface(root, "wlan0", "b8:27:eb:7a:34:39", "brcmfmac", bus="sdio")
    _w(root, "/sys/class/net/eth0/address", "00:e0:4c:36:45:90\n")
    dev = root / "sys/devices/platform/soc/20980000.usb/usb1/1-1/1-1.4/1-1.4:1.0"
    dev.mkdir(parents=True)
    (root / "sys/class/net/eth0/device").symlink_to(dev)
    (root / "sys/bus/usb/drivers/r8152").mkdir(parents=True)
    (dev / "driver").symlink_to(root / "sys/bus/usb/drivers/r8152")


def test_a_pi_with_neither_bus_enabled_has_both_read_and_nothing_left_behind(tmp_path,
                                                                             monkeypatch):
    """rpiz-4: its census probe (2026-09-26) once left the ID bus's overlay
    loaded, where `dtparam -l` still showed it hours later. Both buses are
    now read through their GPIO lines, and the kernel is as it was."""
    zero_bonnet_tree(tmp_path)
    monkeypatch.setattr(probe, "ROOT", str(tmp_path))
    rec = Recorder()
    _commands(monkeypatch, rec)
    seen = _user_bus_lines(monkeypatch)

    d = probe.collect()
    v = probe.verdict(d)
    assert d["header_buses_read"] == {"id": True, "user": True}
    assert seen == ["id", "user"]
    assert not any("could not be read" in e for e in v["evidence"])
    assert v["summary"]["header"] == ["Waveshare PoE-ETH-USB-HUB-HAT"]
    assert rec.bus_work() == []
    assert not list(tmp_path.glob("dev/i2c-*"))


def test_a_user_bus_node_udev_is_still_making_is_waited_for(fake_root, monkeypatch):
    """The adapter there and i2c-dev loaded, the node not yet: udev is
    making it, and the bus is read through it once it comes."""
    (fake_root / "dev/i2c-1").unlink()
    (fake_root / "sys/bus/i2c/devices/i2c-1").mkdir(parents=True)
    (fake_root / "sys/module/i2c_dev").mkdir(parents=True)
    monkeypatch.setattr(probe, "BUS_SETTLE_S", 5.0)
    monkeypatch.setattr("time.sleep", lambda s: _w(fake_root, "/dev/i2c-1", ""))
    monkeypatch.setattr(probe, "i2c_scan", lambda bus, **kw: ["20"] if bus == 1 else [])
    monkeypatch.setattr(probe, "open_lines", lambda chip, bus: (
        SimBus() if bus.role == "id" else pytest.fail("GPIO2/3 requested")))
    d = probe.collect()
    assert d["header_i2c"] == ["20"]
    assert d["header_buses_read"] == {"id": True, "user": True}


@pytest.mark.parametrize("loaded", [False, True])
def test_a_user_bus_adapter_with_no_node_is_an_error_and_nothing_is_touched(fake_root,
                                                                           monkeypatch, loaded):
    """config.txt's dtparam=i2c_arm=on with no i2c-dev: GPIO2/3 belong to
    the kernel's I2C driver. The probe neither loads the module nor takes
    the pins, and says so rather than call the bus empty."""
    monkeypatch.setattr(probe, "BUS_SETTLE_S", 0.0)
    (fake_root / "dev/i2c-1").unlink()
    _w(fake_root, "/sys/bus/i2c/devices/i2c-1/name", "1f00074000.i2c\n")
    if loaded:
        (fake_root / "sys/module/i2c_dev").mkdir(parents=True)

    def refuse(args, timeout=15):
        pytest.fail(f"the user bus read ran {args!r}")
    monkeypatch.setattr(probe, "open_lines", lambda chip, bus: (
        SimBus() if bus.role == "id" else pytest.fail("GPIO2/3 requested")))
    monkeypatch.setattr(probe, "i2c_scan", lambda *a, **kw: pytest.fail("scanned"))
    pins_read = []
    real_pins = probe.pin_states
    monkeypatch.setattr(probe, "pin_states", lambda label, bus, sources=None: (
        pins_read.append(bus.role) or real_pins(label, bus, sources)))
    with pytest.raises(probe.UserBusError) as err:
        probe.user_bus_scan(1, (2, 3))
    module = "loaded, and no node came" if loaded else "not loaded"
    assert str(err.value) == (
        "the kernel's I2C adapter i2c-1 (1f00074000.i2c) is on GPIO2/3, but there is no "
        f"/dev/i2c-1 to read it through (i2c-dev is {module}): the header's user bus was not "
        "read. The probe neither loads modules for it nor drives pins a kernel driver has")
    assert pins_read == [], "not even the pins were read"
    _commands(monkeypatch, refuse)
    with pytest.raises(probe.UserBusError):
        probe.collect(user_bus=True)


def test_an_orange_pi_with_an_adapter_but_no_node_still_runs_no_sudo(opi_root):
    """The Orange Pi declares no GPIO lines for its buses: the probe takes
    what it has and never runs sudo there, even where i2c-dev would bring a
    node up."""
    root, calls = opi_root
    for bus in (0, 1):
        (root / f"sys/bus/i2c/devices/i2c-{bus}").mkdir(parents=True)
    d = probe.collect()
    assert calls == []
    assert d["header_buses_read"] == {"id": False, "user": False}


# --- the kernel's i2c modules and nodes, before and after ----------------------
#
# A header-bus read and the lens read compare the /dev/i2c-* nodes and the
# loaded i2c modules (/sys/module/i2c_*) before and after: the i2c_arm
# overlay's i2c_designware modules, left loaded on a Pi 5 (2026-10-17), are
# exactly what that would have caught.

MODPROBE = ["sudo", "modprobe", "i2c-dev"]
UNLOAD = ["sudo", "modprobe", "-r", "i2c-dev"]


def test_host_state_lists_the_loaded_i2c_modules(fake_root):
    for module in ("i2c_dev", "i2c_designware_core", "i2c_brcmstb", "spi_bcm2835"):
        (fake_root / "sys/module" / module).mkdir(parents=True)
    assert probe.host_state() == {
        "/dev/i2c-*": ["i2c-1"],
        "/sys/module/i2c_*": ["i2c_brcmstb", "i2c_designware_core", "i2c_dev"]}


@pytest.mark.parametrize("role", ["id", "user"])
def test_a_module_a_header_read_leaves_loaded_is_a_host_not_as_found(fake_root, monkeypatch,
                                                                     role):
    def load_designware(*a, **kw):
        (fake_root / "sys/module/i2c_designware_core").mkdir(parents=True, exist_ok=True)
        return SimBus()
    if role == "id":
        monkeypatch.setattr(probe, "open_lines", lambda chip, bus: load_designware())
        call = lambda: probe.id_bus_scan(0, (0, 1))          # noqa: E731
        name = "the HAT ID bus"
    else:
        monkeypatch.setattr(probe, "i2c_scan", lambda *a, **kw: load_designware() and [])
        call = lambda: probe.user_bus_scan(1, (2, 3))        # noqa: E731
        name = "the header's user bus"
    with pytest.raises(probe.HostNotAsFoundError) as err:
        call()
    assert str(err.value) == (
        f"the host is not as it was found, after reading {name}: /sys/module/i2c_* was [] and "
        'is now ["i2c_designware_core"]')


def test_a_node_a_header_read_leaves_is_a_host_not_as_found_even_on_an_orange_pi(opi_root,
                                                                                monkeypatch):
    root, _ = opi_root
    _w(root, "/dev/i2c-0", "")
    monkeypatch.setattr(probe, "i2c_scan", lambda *a, **kw: _w(root, "/dev/i2c-5", "") or [])
    with pytest.raises(probe.HostNotAsFoundError, match=r"after reading the header's user bus: "
                       r'/dev/i2c-\* was \["i2c-0"\] and is now \["i2c-0", "i2c-5"\]'):
        probe.user_bus_scan(0, None)


def test_a_read_that_fails_and_leaves_a_module_says_both(fake_root, monkeypatch):
    def fail(*a, **kw):
        (fake_root / "sys/module/i2c_mux").mkdir(parents=True)
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(probe, "i2c_scan", fail)
    with pytest.raises(probe.HostNotAsFoundError) as err:
        probe.user_bus_scan(1, (2, 3))
    assert str(err.value) == (
        "the host is not as it was found, after reading the header's user bus: the read "
        "failed: [Errno 5] Input/output error; /sys/module/i2c_* was [] and is now "
        '["i2c_mux"]')


def test_a_read_that_fails_with_the_host_as_found_raises_its_own_error(fake_root, monkeypatch):
    def fail(*a, **kw):
        raise OSError("the bus hung")
    monkeypatch.setattr(probe, "i2c_scan", fail)
    with pytest.raises(OSError, match="the bus hung"):
        probe.user_bus_scan(1, (2, 3))


class Host:
    """A Pi's I2C as the kernel keeps it: adapters and, only with i2c-dev
    loaded, their /dev nodes."""

    def __init__(self, root, adapters=(), loaded=False):
        self.root, self.calls = root, []
        self.adapters, self.loaded = set(adapters), loaded
        self.sync()

    def sync(self):
        for bus in sorted(self.adapters | {0, 1, 2}):
            adapter = self.root / f"sys/bus/i2c/devices/i2c-{bus}"
            node = self.root / f"dev/i2c-{bus}"
            if bus in self.adapters:
                adapter.mkdir(parents=True, exist_ok=True)
            elif adapter.exists():
                adapter.rmdir()
            if bus in self.adapters and self.loaded:
                _w(self.root, f"/dev/i2c-{bus}", "")
            elif node.exists():
                node.unlink()
        module = self.root / "sys/module/i2c_dev"
        if self.loaded:
            module.mkdir(parents=True, exist_ok=True)
        elif module.exists():
            module.rmdir()

    def sh(self, args, timeout=15):
        args = list(args)
        self.calls.append(args)
        if args == MODPROBE:
            self.loaded = True
        elif args == UNLOAD:
            self.loaded = False
        elif args == ["vcgencmd", "get_throttled"]:
            return "throttled=0x0"
        self.sync()
        return ""


def _checked(monkeypatch, host, fail):
    """`host` answers every command; the checked ones for which `fail(args)`
    gives a message raise it, as sh_checked does for a timeout or a non-zero
    exit, having done nothing."""
    def sh_checked(args, timeout=15):
        why = fail(list(args))
        if why:
            host.calls.append(list(args))
            raise probe.CommandFailedError(why)
        return host.sh(args, timeout)
    monkeypatch.setattr(probe, "sh_checked", sh_checked)


def test_the_lens_probe_puts_back_its_module_or_says_so(fake_root, monkeypatch):
    host = Host(fake_root, adapters={10})
    _commands(monkeypatch, host.sh)
    assert probe.lens_chip_probe(10) == "unread: the reader printed nothing"
    assert host.calls[0] == MODPROBE
    assert host.calls[-1] == UNLOAD
    assert not host.loaded
    _checked(monkeypatch, host, lambda a: "`sudo modprobe -r i2c-dev` exited 1: in use"
             if a == UNLOAD else None)
    with pytest.raises(probe.HostNotAsFoundError) as err:
        probe.lens_chip_probe(10)
    msg = str(err.value)
    assert msg.startswith("the host is not as it was found, after `sudo modprobe i2c-dev`: "
                          "putting it back failed: `sudo modprobe -r i2c-dev` exited 1: in use")
    assert '/dev/i2c-* was [] and is now ["i2c-10"]' in msg
    assert '/sys/module/i2c_* was [] and is now ["i2c_dev"]' in msg


def test_an_interrupt_mid_lens_read_unloads_the_module_and_goes_on(fake_root, monkeypatch):
    """A KeyboardInterrupt while the reader runs: i2c-dev, loaded for the
    read, is still unloaded, the host is as it was found, and the interrupt
    itself is what comes out."""
    host = Host(fake_root, adapters={10})

    def reader(args, timeout=15):
        if args[:2] == ["sudo", probe.sys.executable or "python3"]:
            host.calls.append(list(args))
            raise KeyboardInterrupt
        return host.sh(args, timeout)
    _commands(monkeypatch, reader)
    with pytest.raises(KeyboardInterrupt):
        probe.lens_chip_probe(10)
    assert host.calls[0] == MODPROBE
    assert host.calls[-1] == UNLOAD
    assert not host.loaded
    assert not (fake_root / "dev/i2c-10").exists()


def test_the_lens_probe_checks_the_modules_even_with_nothing_to_load(fake_root, monkeypatch):
    """i2c-dev already loaded: nothing is run but the reader, and a module
    the read left loaded is still seen."""
    host = Host(fake_root, adapters={10}, loaded=True)

    def reader(args, timeout=15):
        if args[:2] == ["sudo", probe.sys.executable or "python3"]:
            (fake_root / "sys/module/i2c_mux_pinctrl").mkdir(parents=True)
            return "LENS=nak"
        return host.sh(args, timeout)
    _commands(monkeypatch, reader)
    with pytest.raises(probe.HostNotAsFoundError) as err:
        probe.lens_chip_probe(10)
    assert str(err.value) == (
        "the host is not as it was found, after reading 0x0c on i2c-10: /sys/module/i2c_* "
        'was ["i2c_dev"] and is now ["i2c_dev", "i2c_mux_pinctrl"]')
    assert MODPROBE not in host.calls


def test_probe_main_prints_text_and_json(fake_root, capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["probe.py"])
    probe.main()
    out = capsys.readouterr().out
    assert "power   :" in out
    assert "onboard : eth" in out
    # the line says not just what was decided but what decided it
    assert "(no-derived-macs)" in out
    monkeypatch.setattr("sys.argv", ["probe.py", "--json"])
    probe.main()
    assert '"verdict"' in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["fpga.py"])
    fpga.main()
    assert "acorn" in capsys.readouterr().out


# --- tinytapeout: the USB tree, the raw REPL on a pty, and the merge ----------------

TT06_ANSWER = {"machine": "Raspberry Pi Pico with RP2040", "micropython": "1.24.0",
               "sdk": "2.0.4", "sdk_revision": None, "demoboard": "TT06+",
               "carrier_present": True, "carrier_version": None,
               "rom": {"shuttle": "tt06", "repo": "TinyTapeout/tinytapeout-06",
                       "commit": "0f5a1b2c"}, "rom_cached": True,
               "rom_text": "shuttle=tt06\nrepo=TinyTapeout/tinytapeout-06\ncommit=0f5a1b2c\n"}


def _fake_micropython(master, answer, seen):
    """Speak MicroPython's raw REPL protocol on the master side of a pty:
    Ctrl-A gets the banner, code + Ctrl-D gets OK, output, Ctrl-D, Ctrl-D,
    '>' and Ctrl-B the friendly prompt. Records what the host sent."""
    buf = b""
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:
            return
        if not data:
            return
        buf += data
        seen.append(data)
        if b"\x01" in buf:
            os.write(master, b"\r\nraw REPL; CTRL-B to exit\r\n>")
            buf = buf[buf.index(b"\x01") + 1:]
        if b"\x04" in buf:
            code = buf[:buf.index(b"\x04")]
            buf = buf[buf.index(b"\x04") + 1:]
            os.write(master, b"OK")
            if b"import ttboard" in code:
                os.write(master, json.dumps(answer).encode() + b"\r\n")
            os.write(master, b"\x04\x04>")
        if b"\x02" in buf:
            os.write(master, b"\r\nMicroPython v1.24.0 on 2024-10-25\r\n>>> ")
            buf = buf[buf.index(b"\x02") + 1:]


@pytest.fixture
def fake_board():
    """A pty whose far end behaves like a demo board at the REPL; yields
    the tty path and the list of writes the board saw."""
    master, slave = pty.openpty()
    seen: list[bytes] = []
    th = threading.Thread(target=_fake_micropython, args=(master, TT06_ANSWER, seen),
                          daemon=True)
    th.start()
    yield os.ttyname(slave), seen
    os.close(slave)
    os.close(master)


def test_read_repl_speaks_raw_repl(fake_board):
    tty, seen = fake_board
    answer = tinytapeout.read_repl(tty, timeout=5)
    assert answer == TT06_ANSWER
    sent = b"".join(seen)
    assert sent.startswith(b"\r\x03\x03")           # interrupt first
    assert b"\r\x01" in sent
    assert b"\x04" in sent
    assert sent.endswith(b"\r\x02")                  # and back to the friendly REPL
    assert b"_shuttle_props" in sent                 # the cached ROM, never a fresh read


@pytest.mark.parametrize(("stage", "why"), [
    ("no-ok", "did not accept"),
    ("no-output", "snippet's output"),
    ("no-finish", "snippet to finish"),
])
def test_read_repl_leaves_the_raw_repl_when_it_fails(stage, why):
    """A board that enters the raw REPL and then stops answering is still
    sent Ctrl-B: the port's next user expects the friendly prompt."""
    master, slave = pty.openpty()
    seen: list[bytes] = []

    def board():
        buf = b""
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                return
            if not data:
                return
            buf += data
            seen.append(data)
            if b"\x01" in buf:
                os.write(master, b"\r\nraw REPL; CTRL-B to exit\r\n>")
                buf = buf[buf.index(b"\x01") + 1:]
            if b"\x04" in buf:
                buf = buf[buf.index(b"\x04") + 1:]
                if stage != "no-ok":
                    os.write(master, b"OK")
                if stage == "no-finish":
                    os.write(master, b"{}\x04")

    threading.Thread(target=board, daemon=True).start()
    try:
        r = tinytapeout.read_repl(os.ttyname(slave), timeout=1)
        time.sleep(0.2)
    finally:
        os.close(slave)
        os.close(master)
    assert why in r["error"]
    assert b"".join(seen).endswith(b"\r\x03\x03\r\x02")


def test_read_repl_never_hangs():
    master, slave = pty.openpty()               # nobody answers on the far end
    try:
        r = tinytapeout.read_repl(os.ttyname(slave), timeout=1)
    finally:
        os.close(slave)
        os.close(master)
    # the pty's other end is this very process, so the holder is named too
    assert r["error"].startswith("no raw REPL prompt (not MicroPython, or busy)")
    assert "has the port open" in r["error"]
    assert r["holder"].endswith(f"(pid {os.getpid()})")
    assert tinytapeout.read_repl("/nonexistent/ttyACM9", timeout=1)["error"].startswith(
        "cannot open /nonexistent/ttyACM9")
    assert tinytapeout.read_repl("/dev/null", timeout=1)["error"].startswith("cannot open")


def test_read_repl_survives_termios_error_and_a_stalled_write(monkeypatch):
    # a tty that vanishes between open and tcsetattr raises termios.error,
    # which is not an OSError; it must become an error record, not a crash
    def gone(path):
        raise termios.error(5, "Input/output error")
    real_open = tinytapeout.open_tty
    monkeypatch.setattr(tinytapeout, "open_tty", gone)
    assert tinytapeout.read_repl("/dev/ttyACM7") == {
        "error": "cannot open /dev/ttyACM7: (5, 'Input/output error')"}
    monkeypatch.setattr(tinytapeout, "open_tty", real_open)
    # a board that never drains its CDC buffer: os.write keeps saying EAGAIN
    master, slave = pty.openpty()
    try:
        monkeypatch.setattr(tinytapeout.os, "write", lambda fd, data: (_ for _ in ()).throw(
            BlockingIOError(11, "Resource temporarily unavailable")))
        r = tinytapeout.read_repl(os.ttyname(slave), timeout=0.5)
    finally:
        os.close(slave)
        os.close(master)
    assert r["error"].startswith("timed out writing to the board")


def test_read_repl_reports_a_traceback_and_junk(monkeypatch):
    def exec_raises(fd, code, timeout):
        return ("", "Traceback (most recent call last):\n  ...\nOSError: boom\n")
    monkeypatch.setattr(tinytapeout, "open_tty", lambda path: os.open("/dev/null", os.O_RDWR))
    monkeypatch.setattr(tinytapeout, "raw_repl_exec", exec_raises)
    assert tinytapeout.read_repl("x")["error"].startswith("snippet raised: Traceback")
    monkeypatch.setattr(tinytapeout, "raw_repl_exec", lambda fd, c, t: ("nothing here", ""))
    assert tinytapeout.read_repl("x")["error"].startswith("no JSON")
    monkeypatch.setattr(tinytapeout, "raw_repl_exec", lambda fd, c, t: ("{bad", ""))
    assert tinytapeout.read_repl("x")["error"].startswith("bad JSON")


# --- taking the port from the service that holds it ---------------------------

def test_unit_for_pid_names_only_a_system_service(tmp_path, monkeypatch):
    monkeypatch.setattr(tinytapeout, "ROOT", str(tmp_path))
    _w(tmp_path, "/proc/11559/cgroup", "0::/system.slice/fpgas-tt.service\n")
    assert tinytapeout.unit_for_pid("11559") == "fpgas-tt.service"
    # cgroup v1 writes a line per controller; the systemd one carries the unit
    _w(tmp_path, "/proc/2/cgroup",
       "12:devices:/system.slice/foo.service\n1:name=systemd:/system.slice/foo.service\n")
    assert tinytapeout.unit_for_pid("2") == "foo.service"
    # anything under a user's manager is that user's login, never a rig's
    # bridge: not even a user's own service is named
    _w(tmp_path, "/proc/3/cgroup",
       "0::/user.slice/user-1000.slice/user@1000.service/app.slice/bridge.service\n")
    assert tinytapeout.unit_for_pid("3") is None
    # a tmux pane, as captured on ten64 on 2026-09-13: the only .service in
    # its path is the user manager, and stopping that ended every login,
    # terminal and tmux session the user had
    _w(tmp_path, "/proc/5/cgroup",
       "0::/user.slice/user-1001.slice/user@1001.service/app.slice/"
       "tmux-spawn-61c6286b-b978-44e3-b06c-0cddf877b052.scope\n")
    assert tinytapeout.unit_for_pid("5") is None
    _w(tmp_path, "/proc/6/cgroup", "0::/user.slice/user-1001.slice/user@1001.service/init.scope\n")
    assert tinytapeout.unit_for_pid("6") is None
    # a scope beneath a system service is not the service's own process either
    _w(tmp_path, "/proc/7/cgroup", "0::/system.slice/foo.service/payload.scope\n")
    assert tinytapeout.unit_for_pid("7") is None
    # a login session is a scope: nothing here to stop and start again
    _w(tmp_path, "/proc/4/cgroup", "0::/user.slice/user-1000.slice/session-3.scope\n")
    assert tinytapeout.unit_for_pid("4") is None
    assert tinytapeout.unit_for_pid("999") is None          # no such process


def test_on_raspberry_pi_reads_the_device_tree_model(tmp_path, monkeypatch):
    monkeypatch.setattr(tinytapeout, "ROOT", str(tmp_path))
    assert tinytapeout.on_raspberry_pi() is False, "no device tree: not a Pi"
    _w(tmp_path, "/proc/device-tree/model", "Traverse Ten64\0")
    assert tinytapeout.on_raspberry_pi() is False
    _w(tmp_path, "/proc/device-tree/model", "Xunlong Orange Pi PC\0")
    assert tinytapeout.on_raspberry_pi() is False
    _w(tmp_path, "/proc/device-tree/model", "Raspberry Pi 4 Model B Rev 1.4\0")
    assert tinytapeout.on_raspberry_pi() is True


def test_own_pids_include_this_process_and_its_parent():
    pids = tinytapeout.own_pids()
    assert str(os.getpid()) in pids
    assert str(os.getppid()) in pids


@pytest.fixture
def systemctl(monkeypatch):
    """Record every command the service control runs, in order, and let a
    test declare which of them fail. Yields (calls, fails); a key of `fails`
    that appears in a command's text gives that command its result, or the
    next one of a list of them."""
    calls: list[list[str]] = []
    fails: dict[str, tuple[int, str] | list[tuple[int, str]]] = {}

    def fake_run_cmd(args, timeout=20):
        calls.append(list(args))
        for needle, result in fails.items():
            if needle in " ".join(args):
                return result.pop(0) if isinstance(result, list) else result
        return (0, "")
    monkeypatch.setattr(tinytapeout, "run_cmd", fake_run_cmd)
    return calls, fails


@pytest.fixture
def busy_board(monkeypatch):
    """A port that is busy on the first open and answers on the next, held
    by pid 11559 of fpgas-tt.service."""
    opens = []

    def open_tty(path):
        opens.append(path)
        if len(opens) == 1:
            raise OSError(errno.EBUSY, "Device or resource busy")
        return os.open("/dev/null", os.O_RDWR)
    monkeypatch.setattr(tinytapeout, "open_tty", open_tty)
    monkeypatch.setattr(tinytapeout, "port_holder_info", lambda tty: ("python3", "11559"))
    monkeypatch.setattr(tinytapeout, "unit_for_pid", lambda pid: "fpgas-tt.service")
    monkeypatch.setattr(tinytapeout, "on_raspberry_pi", lambda: True)
    monkeypatch.setattr(tinytapeout, "raw_repl_exec",
                        lambda fd, code, timeout: (json.dumps(TT06_ANSWER), ""))
    return opens


def test_a_busy_port_is_taken_from_its_service_and_given_back(busy_board, systemctl):
    calls, _ = systemctl
    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert answer["sdk"] == TT06_ANSWER["sdk"], "the board was read once the port was free"
    assert answer["service"] == {"unit": "fpgas-tt.service", "stopped": True,
                                 "deadman": True, "restored": True}
    ran = [" ".join(c) for c in calls]
    armed = next(i for i, c in enumerate(ran) if "systemd-run" in c)
    # matched exactly, not by suffix: what the deadman is armed *with* is
    # itself "systemctl start fpgas-tt.service", so a loose match here
    # would find the arming and call it the restart
    stopped = ran.index("sudo -n systemctl stop fpgas-tt.service")
    started = ran.index("sudo -n systemctl start fpgas-tt.service")
    # the deadman is armed before the stop, never after: the window it
    # covers has to begin where the risk does
    assert armed < stopped < started
    assert f"--on-active={tinytapeout.RESTORE_DELAY}s" in ran[armed]
    assert "--unit=" + tinytapeout.RESTORE_UNIT in ran[armed]
    # and it is cancelled only once the service is back by the normal path
    assert ran[-1].endswith(f"stop {tinytapeout.RESTORE_UNIT}.timer")
    assert all(c[:2] == ["sudo", "-n"] for c in calls), "every one of these needs root"


def test_a_failed_restart_leaves_the_deadman_armed(busy_board, systemctl):
    calls, fails = systemctl
    fails["start fpgas-tt.service"] = (1, "Job for fpgas-tt.service failed")

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert answer["service"]["restored"] is False
    assert answer["service"]["restore_error"].startswith("Job for")
    # the timer is now the only thing left that will bring the service
    # back, so it must not be cancelled: the one mention of it is the
    # stale-timer clear that arming does first
    ran = [" ".join(c) for c in calls]
    armed = next(i for i, c in enumerate(ran) if "systemd-run" in c)
    assert f"sudo -n systemctl stop {tinytapeout.RESTORE_UNIT}.timer" not in ran[armed:]


def test_a_deadman_that_failed_before_is_cleared_before_the_next_is_armed(busy_board, systemctl):
    """systemd-run refuses the name of a unit still loaded as failed."""
    calls, _ = systemctl
    tinytapeout.read_repl("/dev/ttyACM0", timeout=5)
    ran = [" ".join(c) for c in calls]
    cleared = ran.index(f"sudo -n systemctl reset-failed {tinytapeout.RESTORE_UNIT}.service")
    assert cleared < next(i for i, c in enumerate(ran) if "systemd-run" in c)


def test_a_bridge_that_ignores_sigterm_is_killed_and_given_back(busy_board, systemctl):
    """A TT03.5 rig's bridge held out against SIGTERM for systemd's whole
    90 s (2026-10-18). The rig is the reader's while it is read, so the
    service is killed, the board read, and the service started again."""
    calls, fails = systemctl
    fails["stop fpgas-tt.service"] = [(1, "timed out after 20 s"), (0, "")]

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert answer["sdk"] == TT06_ANSWER["sdk"], "the board was read once it was killed"
    assert answer["service"] == {"unit": "fpgas-tt.service", "stopped": True,
                                 "deadman": True, "restored": True, "killed": True}
    ran = [" ".join(c) for c in calls]
    stopped = ran.index("sudo -n systemctl stop fpgas-tt.service")
    killed = ran.index("sudo -n systemctl kill --signal=SIGKILL fpgas-tt.service")
    started = ran.index("sudo -n systemctl start fpgas-tt.service")
    assert stopped < killed < started
    # stopped again after the kill: Restart=always would bring it back
    again = ran.index("sudo -n systemctl stop fpgas-tt.service", killed)
    assert killed < again < started
    # the deadman is armed afresh once the bridge is killed: the stop's own
    # timeout has used up part of its delay, and it once fired mid-read
    rearmed = [i for i, c in enumerate(ran) if "systemd-run" in c]
    assert len(rearmed) == 2
    assert killed < rearmed[1] < started


def test_a_bridge_not_stopped_after_the_kill_is_not_called_stopped(busy_board, systemctl):
    calls, fails = systemctl
    fails["stop fpgas-tt.service"] = [(1, "timed out after 20 s"), (1, "still there")]

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert "killing it failed: still there" in answer["error"]
    assert answer["service"] == {"unit": "fpgas-tt.service", "stopped": False,
                                 "deadman": True, "restored": None, "killed": False}
    assert calls[-1] == ["sudo", "-n", "systemctl", "stop", "fpgas-tt.service"]


def test_a_bridge_that_cannot_be_killed_leaves_the_deadman_armed(busy_board, systemctl):
    """The stop is still running in systemd and stops the unit after the
    probe has given up, so the timer must stay to start it again."""
    calls, fails = systemctl
    fails["stop fpgas-tt.service"] = (1, "timed out after 20 s")
    fails["kill --signal=SIGKILL"] = (1, "Failed to kill unit")

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert answer["error"].startswith("stopping fpgas-tt.service failed")
    assert "killing it failed" in answer["error"]
    assert answer["service"] == {"unit": "fpgas-tt.service", "stopped": False,
                                 "deadman": True, "restored": None, "killed": False}
    assert not any(" ".join(c).endswith(f"stop {tinytapeout.RESTORE_UNIT}.timer")
                   for c in calls[2:]), "armed, then never cancelled"


def test_nothing_is_stopped_without_passwordless_sudo(busy_board, systemctl):
    calls, fails = systemctl
    fails["true"] = (1, "sudo: a password is required")

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert "no passwordless sudo" in answer["error"]
    assert "fpgas-tt.service" in answer["error"]
    assert not any("systemctl stop" in " ".join(c) for c in calls)


def test_nothing_is_stopped_when_the_holder_is_not_a_service(busy_board, systemctl,
                                                             monkeypatch):
    calls, _ = systemctl
    monkeypatch.setattr(tinytapeout, "unit_for_pid", lambda pid: None)

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)

    assert "python3 (pid 11559) is not part of a system service" in answer["error"]
    assert calls == []


def test_nothing_is_stopped_on_a_machine_that_is_not_a_pi(busy_board, systemctl, monkeypatch):
    calls, _ = systemctl
    monkeypatch.setattr(tinytapeout, "on_raspberry_pi", lambda: False)

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1)

    assert "not a Raspberry Pi" in answer["error"]
    assert "service" not in answer
    assert calls == [], "not even sudo is asked about off a Pi"


@pytest.mark.parametrize("unit", ["user@1001.service", "tmux-server.service", "ssh.service",
                                  "getty@ttyACM0.service", "fpgas-tt-other.service"])
def test_only_the_tiny_tapeout_bridge_is_ever_stopped(busy_board, systemctl, monkeypatch, unit):
    calls, _ = systemctl
    monkeypatch.setattr(tinytapeout, "unit_for_pid", lambda pid: unit)

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1)

    assert f"{unit} holds it and is left alone" in answer["error"]
    assert "service" not in answer
    assert calls == [], "not even sudo is asked about"


def test_a_port_held_by_the_probe_itself_is_never_taken(busy_board, systemctl, monkeypatch):
    calls, _ = systemctl
    monkeypatch.setattr(tinytapeout, "port_holder_info",
                        lambda tty: ("python3", str(os.getppid())))

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1)

    assert "is this probe itself" in answer["error"]
    assert calls == []


@pytest.mark.parametrize(("unit", "pi"), [("user@1001.service", True),
                                          ("fpgas-tt.service", False)])
def test_take_port_from_refuses_on_its_own(systemctl, monkeypatch, unit, pi):
    calls, _ = systemctl
    monkeypatch.setattr(tinytapeout, "on_raspberry_pi", lambda: pi)
    with pytest.raises(ValueError, match="refusing to stop"):
        tinytapeout.take_port_from("/dev/ttyACM0", 1, unit)
    assert calls == []


@pytest.mark.parametrize(("args", "shell"), [
    (["sudo", "-n", "true"], False), (["/usr/bin/systemctl", "stop", "x"], False),
    ("sudo -n true", True), ("echo hi; systemd-run true", True),
])
def test_tests_cannot_start_privileged_commands_here(args, shell):
    # the guard in conftest.py fails the test before the process exists,
    # so none of these ever reaches the machine running the suite
    with pytest.raises(pytest.fail.Exception, match="tried to run"):
        subprocess.run(args, shell=shell)


def test_the_guard_cannot_be_swallowed_by_run_cmd():
    # run_cmd turns every OSError into a return code; the guard's failure
    # is not an OSError, so it still ends the test
    with pytest.raises(pytest.fail.Exception, match="tried to run"):
        tinytapeout.run_cmd(["sudo", "-n", "true"])
    with pytest.raises(pytest.fail.Exception, match="tried to run"):
        tinytapeout.can_sudo()


def test_no_stop_service_leaves_a_busy_port_alone(busy_board, systemctl):
    """--no-stop-service leaves the service running AND leaves its port
    alone. It does not open the port instead: the bridge does not hold it
    exclusively, so the open would succeed and the two readers would split
    the board's answers between them."""
    calls, _ = systemctl
    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1, take_port=False)
    assert "fpgas-tt.service holds /dev/ttyACM0" in answer["error"]
    assert "--no-stop-service" in answer["error"]
    assert answer["holder"] == "python3 (pid 11559)"
    assert "service" not in answer
    assert calls == [], "the service was never even asked about"


def test_a_port_that_stays_busy_after_the_stop_is_reported(busy_board, systemctl,
                                                           monkeypatch):
    def always_busy(path):
        raise OSError(errno.EBUSY, "Device or resource busy")
    monkeypatch.setattr(tinytapeout, "open_tty", always_busy)

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1)

    assert "was stopped but /dev/ttyACM0 stayed busy" in answer["error"]
    # still handed back, even though the read got nothing out of it
    assert answer["service"]["restored"] is True


def test_service_note_says_what_happened_to_the_unit():
    note = tinytapeout.service_note
    assert note({"unit": "x.service", "stopped": True, "restored": True}) == (
        "x.service was stopped for the read and started again")
    assert note({"unit": "x.service", "stopped": False}) == (
        "x.service holds the port and was left running")
    assert note({"unit": "x.service", "stopped": True, "restored": False,
                 "restore_error": "boom", "deadman": True}) == (
        "x.service was stopped for the read and DID NOT restart: boom (a timer will retry)")


def test_the_verdict_carries_what_was_done_to_the_service(busy_board, systemctl):
    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=5)
    d = {"usb": [{"id": "2e8a:0005", "path": "1-1.2", "serial": "E6", "tty": "/dev/ttyACM0",
                  "manufacturer": "MicroPython", "product": "Board in FS mode"}],
         "repl": {"1-1.2": answer}}
    board = tinytapeout.tinytapeout_verdict(d)[0]
    assert "fpgas-tt.service was stopped for the read and started again" in board["how"]


def test_run_cmd_never_raises():
    assert tinytapeout.run_cmd(["/nonexistent/binary"])[0] == 127
    assert tinytapeout.run_cmd(["sleep", "5"], timeout=1) == (124, "timed out after 1 s")
    assert tinytapeout.run_cmd(["echo", "hello"]) == (0, "hello")


def test_tinytapeout_collect_walks_the_usb_tree(fake_root, monkeypatch):
    asked = []

    def fake_read_repl(tty, timeout=10, take_port=True, read_rom=False):
        asked.append(tty)
        return TT06_ANSWER
    monkeypatch.setattr(tinytapeout, "read_repl", fake_read_repl)
    t = tinytapeout.collect_tinytapeout()
    assert [u["id"] for u in t["usb"]] == ["2e8a:0005", "2e8a:0003"]
    assert t["usb"][0]["tty"] == "/dev/ttyACM0"
    assert t["usb"][0]["serial"] == "E6614C311B7A7A37"
    assert asked == ["/dev/ttyACM0"], "only the MicroPython device is asked, not BOOTSEL"
    assert [b["kind"] for b in t["boards"]] == ["tinytapeout"]
    assert t["summary"][0]["shuttle"] == "tt06"
    assert t["summary"][0]["demoboard_version"] == "v2.0.1"
    # without the REPL the same device is a candidate only
    t = tinytapeout.collect_tinytapeout(repl=False)
    assert t["repl"] is None
    assert [b["kind"] for b in t["boards"]] == ["rp2-micropython"]
    assert t["summary"] == []


def test_merge_tinytapeout_into_probe_document(fake_root, monkeypatch):
    monkeypatch.setattr(tinytapeout, "read_repl",
                        lambda tty, timeout=10, take_port=True, read_rom=False:
                        TT06_ANSWER)
    d = probe.collect()
    d["verdict"] = probe.verdict(d)
    tinytapeout.merge_tinytapeout(d, tinytapeout.collect_tinytapeout())
    assert d["verdict"]["summary"]["tinytapeout"][0]["usb_serial"] == "E6614C311B7A7A37"
    assert d["tinytapeout"]["repl"]["1-1.2"]["sdk"] == "2.0.4"
    assert d["verdict"]["tinytapeout"][0]["chip_url"] == "https://tinytapeout.com/chips/tt06/"


def test_tinytapeout_main_prints_text_and_json(fake_root, capsys, monkeypatch):
    monkeypatch.setattr(tinytapeout, "read_repl",
                        lambda tty, timeout=10, take_port=True, read_rom=False:
                        TT06_ANSWER)
    monkeypatch.setattr("sys.argv", ["tinytapeout.py"])
    tinytapeout.main()
    out = capsys.readouterr().out
    assert "tt     : TT06 on demo board TT06+" in out
    monkeypatch.setattr("sys.argv", ["tinytapeout.py", "--json", "--no-repl"])
    tinytapeout.main()
    out = capsys.readouterr().out
    assert '"repl": null' in out
    monkeypatch.setattr("sys.argv", ["tinytapeout.py", "--no-repl"])
    tinytapeout.main()
    assert "candidate (MicroPython RP2 2e8a:0005" in capsys.readouterr().out
    fpga_answer = dict(TT06_ANSWER, rom={"shuttle": "FPGA", "repo": "", "commit": ""})
    tinytapeout.describe(tinytapeout.tinytapeout_verdict(
        {"usb": tinytapeout.usb_candidates(), "repl": {"1-1.2": fpga_answer}}))
    assert "tt     : FPGA breakout" in capsys.readouterr().out
    tinytapeout.describe([])
    assert "none found" in capsys.readouterr().out


def test_armbian_release_is_read_when_a_board_has_one(opi_root):
    """The pool's Orange Pis netboot Raspbian, so none of them carries
    /etc/armbian-release; a board that does is still reported, since
    Armbian is what an Orange Pi normally runs."""
    root, _calls = opi_root
    _w(root, "/etc/armbian-release",
       "# PLEASE DO NOT EDIT THIS FILE\nBOARD=orangepipc\nBOARD_NAME=\"Orange Pi PC\"\n"
       "BOARDFAMILY=sun8i\nLINUXFAMILY=sunxi\nARCH=arm\nBOARD_TYPE=csc\nBRANCH=current\n"
       "VERSION=26.8.0-trunk.170\n")
    d = probe.collect()
    assert d["armbian"]["VERSION"] == "26.8.0-trunk.170"
    assert d["armbian"]["BOARD_NAME"] == "Orange Pi PC"
    assert any(e.startswith("Armbian 26.8.0-trunk.170 on board id orangepipc")
               for e in probe.verdict(d)["evidence"])


# The first 64 bytes of the ID EEPROM on the Digilent Pmod HAT Adaptor fitted
# to pi-sw2-p22, the fleet's Orange Pi PC, read off i2c-1 on 2026-09-13. A
# HAT does not know what it is plugged into: this is byte for byte the
# format a Pi would read, which is the whole reason the probe can share one
# code path across the two boards.
OPI_PMOD_EEPROM = bytes.fromhex(
    "522d5069010002006c0000000100000030000000"
    "aaff3b3624884da972423c0955f9126c01000100"
    "0810446967696c656e74506d6f64204841542041646170746f72"
)


def test_orange_pi_reads_a_hat_eeprom_off_its_own_id_bus(opi_root, monkeypatch):
    """An Orange Pi is probed exactly as a Pi is. Its header's ID pins are
    i2c-1, not the Pi's i2c-0, so a scan of the wrong bus would find
    nothing: this pins the bus the board declares as much as the decode."""
    root, _calls = opi_root
    _w(root, "/dev/i2c-0", "")
    _w(root, "/dev/i2c-1", "")

    read_from = []

    def fake_eeprom_read(bus, addr, length=256):
        read_from.append((bus, addr))
        if bus == 1 and addr == 0x50:
            return OPI_PMOD_EEPROM.ljust(length, b"\xff")
        return None

    monkeypatch.setattr(probe, "eeprom_read", fake_eeprom_read)
    monkeypatch.setattr(probe, "i2c_scan", lambda bus, **kw: [])
    d = probe.collect()

    assert {bus for bus, _addr in read_from} == {1}, "only the declared ID bus is read"
    assert list(d["hat_eeproms"]) == ["0x50"]
    assert d["hat_eeproms"]["0x50"]["product"] == "Pmod HAT Adaptor"
    assert d["hat_eeproms"]["0x50"]["vendor"] == "Digilent"
    v = probe.verdict(d)
    assert "Pmod HAT Adaptor" in v["summary"]["header"]


def test_a_board_with_no_declared_header_buses_is_not_scanned(fake_root, monkeypatch):
    """An unknown board declares no buses, so nothing is read. Scanning
    whatever /dev/i2c-* happens to exist would be unsafe: the Orange Pi's
    i2c-3 is an HDMI DDC line that acknowledges all 117 addresses."""
    _w(fake_root, "/proc/device-tree/model", "Some Other SBC\0")
    _w(fake_root, "/proc/device-tree/compatible", "vendor,other-sbc\0")
    _w(fake_root, "/dev/i2c-0", "")
    _w(fake_root, "/dev/i2c-3", "")

    def boom(*a, **k):
        raise AssertionError("an undeclared bus must never be touched")

    monkeypatch.setattr(probe, "eeprom_read", boom)
    monkeypatch.setattr(probe, "i2c_scan", boom)
    d = probe.collect()
    assert d["board"] == "other"
    assert d["hat_eeproms"] == {}
    assert d["header_i2c"] is None


def test_a_held_port_is_never_shared(busy_board, systemctl, monkeypatch):
    """A port someone else holds is taken or left alone, never shared.

    The holder does not have to hold it exclusively -- the rig's bridge
    does not -- so open() would succeed and the two readers would split the
    board's answers, which reads as a mute board and writes into a stream
    someone else is reading. So nothing is opened when the port cannot be
    had outright, whether that is because --no-stop-service was given or
    because the holder is not one this probe may stop.
    """
    calls, _ = systemctl
    opened = []
    monkeypatch.setattr(tinytapeout, "open_tty",
                        lambda path: opened.append(path) or os.open("/dev/null", os.O_RDWR))

    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1, take_port=False)
    assert opened == [], "--no-stop-service must not open a port the bridge is streaming"
    assert "--no-stop-service" in answer["error"]
    assert answer["holder"] == "python3 (pid 11559)"
    assert calls == [], "and it asks nothing of systemd"

    monkeypatch.setattr(tinytapeout, "unit_for_pid", lambda pid: "something-else.service")
    answer = tinytapeout.read_repl("/dev/ttyACM0", timeout=1)
    assert opened == [], "a holder that may not be stopped is not shared with either"
    assert "something-else.service holds it and is left alone" in answer["error"]


def test_a_port_this_probe_itself_holds_is_still_read(monkeypatch):
    """The probe's own fd is not a competing reader: the pty tests hold one
    end themselves, and a rig where the probe's own parent has the port is
    not a port being streamed by anyone else."""
    monkeypatch.setattr(tinytapeout, "port_holder_info",
                        lambda tty: ("pytest", str(os.getpid())))
    assert tinytapeout.foreign_holder("/dev/ttyACM0") is None


# A release asset built here, with the layout the release documents: the
# binary under bin/ and the spiOverJtag bridges under share/. The fake binary
# answers --help the way a build carrying the flash-info series does, which
# is the only question asked of it.
OFL_VERSION = "1.1.1+fpgasonline.0.0.post12"
OFL_ASSET = f"openFPGALoader-{OFL_VERSION}-linux-arm64.tar.gz"
OFL_INDEX = {"series": "v0.0", "latest": {"stable": {"openfpgaloader": {
    "arm64": {"asset": OFL_ASSET, "version": OFL_VERSION}}}}}


def _release_tarball():
    import io
    import tarfile

    root = f"openFPGALoader-{OFL_VERSION}-linux-arm64"
    fake = b"#!/bin/sh\necho '      --flash-info-json arg     write it out'\n"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, blob, mode in (
                (root + "/bin/openFPGALoader", fake, 0o755),
                (root + "/share/openFPGALoader/spiOverJtag_xc7a100tfgg484.bit.gz",
                 b"not really a bitstream", 0o644),
                (root + "/README.txt", b"set OPENFPGALOADER_SOJ_DIR\n", 0o644)):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(blob), mode
            archive.addfile(info, io.BytesIO(blob))
    return buf.getvalue()


def _serve(monkeypatch, tmp_path, tarball, digest=None):
    """Stand in for the release: the index, the digest, and the asset."""
    import hashlib

    blob = tarball
    sums = f"{digest or hashlib.sha256(blob).hexdigest()}  {OFL_ASSET}\n"
    pages = {fpga.OFL_LATEST_JSON: json.dumps(OFL_INDEX).encode(),
             OFL_ASSET + ".sha256": sums.encode(), OFL_ASSET: blob}

    def get(url, timeout=180):
        for name, body in pages.items():
            if url.endswith("/" + name):
                return body
        return None

    monkeypatch.setattr(fpga, "ofl_get", get)
    monkeypatch.setattr(fpga, "OFL_CACHE", str(tmp_path / "cache"))
    # the host has one copy, too old; anything run out of the cache is new
    monkeypatch.setattr(fpga, "ofl_installed", lambda: ["/usr/bin/openFPGALoader"])
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (
        (0, "      --flash-info-json arg") if args[0].startswith(str(tmp_path))
        else (0, "      --detect   detect FPGA")))
    monkeypatch.setattr(os, "uname", lambda: ("Linux", "h", "6", "#1", "aarch64"))


def test_every_openfpgaloader_on_the_path_is_found_once_in_path_order(monkeypatch,
                                                                      tmp_path):
    """rpi5-netv2 has three: a hand-installed v1.1.0 in /usr/local/bin, the
    package's in /usr/bin, and /bin, which is /usr/bin under another name."""
    local, usr = tmp_path / "local", tmp_path / "usr"
    for d in (local, usr):
        d.mkdir()
        (d / "openFPGALoader").write_text("#!/bin/sh\n")
        (d / "openFPGALoader").chmod(0o755)
    (tmp_path / "bin").symlink_to(usr)
    (tmp_path / "noexec").mkdir()
    (tmp_path / "noexec" / "openFPGALoader").write_text("not a program\n")
    monkeypatch.setenv("PATH", os.pathsep.join(
        str(tmp_path / d) for d in ("noexec", "local", "usr", "bin", "missing")))
    monkeypatch.setattr(fpga, "OFL_SYSTEM_DIRS", ())
    assert fpga.ofl_installed() == [str(local / "openFPGALoader"),
                                    str(usr / "openFPGALoader")]


def test_an_old_copy_first_on_the_path_does_not_hide_a_new_one(monkeypatch):
    """Measured on rpi5-netv2, 2026-09-22: /usr/local/bin/openFPGALoader is a
    v1.1.0 no package owns, and it shadows the packaged v1.1.1 in /usr/bin,
    for the collecting user and under sudo alike. Asking only the first copy
    said the host could not read a flash, when it could."""
    helps = {"/usr/local/bin/openFPGALoader": "      --detect   detect FPGA",
             "/usr/bin/openFPGALoader": "      --flash-info-json arg"}
    monkeypatch.setattr(fpga, "ofl_installed", lambda: list(helps))
    monkeypatch.setattr(fpga, "sh_rc", lambda args, timeout=15: (0, helps[args[0]]))
    tool = fpga.openfpgaloader_tool()
    assert tool == {"argv": ["sudo", "/usr/bin/openFPGALoader"], "source": "host",
                    "flash_info": True}


def test_a_host_whose_openfpgaloader_is_too_old_fetches_one_that_is_not(
        monkeypatch, tmp_path):
    """Most of these Pis carry a distro openFPGALoader from before the
    flash-info series existed, and a flash read is now the difference between
    a label and no label. So the probe fetches the published static build --
    verifying it against the digest published beside it before anything is
    executed -- and runs it with its own bridge bitstreams, without which a
    Xilinx flash read cannot happen at all."""
    _serve(monkeypatch, tmp_path, _release_tarball())
    tool = fpga.openfpgaloader_tool()
    assert tool["flash_info"] is True
    assert tool["source"] == OFL_ASSET
    assert tool["version"] == OFL_VERSION
    assert tool["argv"][:2] == ["sudo", "env"]
    assert tool["argv"][2].startswith("OPENFPGALOADER_SOJ_DIR=")
    assert tool["argv"][2].endswith("/share/openFPGALoader")
    assert tool["argv"][3].endswith("/bin/openFPGALoader")
    assert os.access(tool["argv"][3], os.X_OK)
    # the bridges are the whole reason the asset is a tarball
    bridges = tool["argv"][2].split("=", 1)[1]
    assert os.listdir(bridges) == ["spiOverJtag_xc7a100tfgg484.bit.gz"]
    # ...and a second call is a cache hit: nothing is fetched or re-verified
    fetched = []
    real = fpga.ofl_get
    monkeypatch.setattr(fpga, "ofl_get", lambda url, timeout=180: (
        fetched.append(url) or real(url, timeout)))
    again = fpga.openfpgaloader_tool()
    assert again["argv"] == tool["argv"]
    assert again["sha256"] is None
    assert [u for u in fetched if u.endswith(OFL_ASSET)] == []
    # ...and with no route out at all, the build already here is still used,
    # which on a rig with no path to GitHub is the difference between a
    # label and none
    monkeypatch.setattr(fpga, "ofl_get", lambda url, timeout=180: None)
    offline = fpga.openfpgaloader_tool()
    assert offline["argv"] == tool["argv"]
    assert offline["cached"] is True
    assert offline["version"] == OFL_VERSION


def test_a_download_that_does_not_match_its_digest_is_never_run(monkeypatch,
                                                                tmp_path):
    """The digest is the only thing between a download and a binary handed to
    sudo on a host full of hardware, so a mismatch is not a warning. Nothing
    is unpacked, nothing is cached, and the probe falls back to whatever the
    host has -- saying why."""
    _serve(monkeypatch, tmp_path, _release_tarball(), digest="0" * 64)
    tool = fpga.openfpgaloader_tool()
    assert tool["flash_info"] is False
    assert tool["source"] == "host"
    assert "did not match its published sha256" in tool["why"]
    assert not os.path.exists(str(tmp_path / "cache"
                                  / f"openFPGALoader-{OFL_VERSION}-linux-arm64"))


def test_a_tarball_that_would_write_outside_the_cache_is_refused(monkeypatch,
                                                                 tmp_path):
    """Python 3.5 has no extraction filter and this tarball came off the
    network, so every member is checked before anything is written."""
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        info = tarfile.TarInfo("../escaped")
        info.size = 3
        archive.addfile(info, io.BytesIO(b"no!"))
    assert fpga.ofl_unpack(buf.getvalue(), str(tmp_path)) is False
    assert not os.path.exists(str(tmp_path.parent / "escaped"))


def test_no_static_build_is_fetched_for_a_host_nothing_is_built_for(monkeypatch,
                                                                    tmp_path):
    """The workstation running the tests is one of these, and it has no FPGA
    on it either. Saying so beats fetching an aarch64 binary for an x86."""
    _serve(monkeypatch, tmp_path, _release_tarball())
    monkeypatch.setattr(os, "uname", lambda: ("Linux", "h", "6", "#1", "x86_64"))
    tool = fpga.openfpgaloader_tool()
    assert tool["flash_info"] is False
    assert "no static build is published for x86_64" in tool["why"]


def test_a_summary_saying_where_its_flash_was_read_loads():
    """Every key fpga_summary writes has to be one the label side can load:
    FpgaBoard is built with **, so a key it lacks is a TypeError there."""
    from rpi_hwid.model import FpgaBoard
    (entry,) = fpga.fpga_summary([{"kind": "acorn", "flash_source": "pcie",
                                   "flash_jedec": "0x010219"}])
    assert FpgaBoard(**entry).flash_source == "pcie"


def _probe_with(monkeypatch, out, err, timed_out=False):
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/fpgas-verify")
    monkeypatch.setattr(fpga, "sh_split_timed", lambda args, timeout=15: (out, err, timed_out))
    monkeypatch.setattr(fpga.os, "geteuid", lambda: 0)
    return fpga.identity_probe()


def test_nothing_printed_says_so_with_stderr(monkeypatch):
    res = _probe_with(monkeypatch, "", "fpgas-verify: no board configured\n")
    assert res["error"] == ("fpgas-verify printed nothing "
                            "(stderr: fpgas-verify: no board configured)")
    assert res["document"] is None


def test_a_timeout_is_a_board_busy(monkeypatch):
    res = _probe_with(monkeypatch, "", "", timed_out=True)
    assert res["error"] == "fpgas-verify did not answer within 60 s (a board busy?)"


def test_a_board_whose_stderr_says_timeout_is_not_a_timeout(monkeypatch):
    """p47: a valid document, one board's flash read having timed out."""
    res = _probe_with(monkeypatch, IDENTITY_P48.read_text(),
                      "acorn: flash_uid: uartbone: timeout: no answer\n")
    assert res["error"] is None
    assert res["read"]


def test_stderr_is_shown_in_whole_lines(monkeypatch):
    err = ("usage: fpgas-verify [-h] [--list] [--board BOARD] [--no-probe] [--update]\n"
           "                    [--variant VARIANT] [--port PORT] [--images DIR]\n"
           "                    [--state FILE] [--report FILE] [--no-publish]\n"
           "fpgas-verify: error: unrecognized arguments: --identify\n")
    res = _probe_with(monkeypatch, "", err)
    assert res["error"].startswith("fpgas-verify printed nothing (stderr: ")
    shown = res["error"][len("fpgas-verify printed nothing (stderr: "):-1]
    lines = [line.strip() for line in err.strip().splitlines()]
    assert all(part in lines for part in shown.split(" | "))
    assert shown.endswith("fpgas-verify: error: unrecognized arguments: --identify")


@pytest.mark.parametrize(("boards", "seconds"), [(0, 60), (1, 60), (2, 90), (4, 150)])
def test_identify_is_given_thirty_seconds_a_board(boards, seconds):
    assert fpga.identity_timeout(boards) == seconds


def test_out_of_time_it_is_asked_to_stop_before_it_is_killed(monkeypatch):
    """SIGTERM first, so fpgas-verify's finally blocks put the pins back;
    SIGKILL only after the grace."""
    events = []

    class Stubborn:
        def __init__(self, args, **kw):
            events.append(("start", args[0]))
            self.calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls < 3:
                raise fpga.subprocess.TimeoutExpired("x", timeout)
            return "", "killed"

        def terminate(self):
            events.append("TERM")

        def kill(self):
            events.append("KILL")
    monkeypatch.setattr(fpga.subprocess, "Popen", Stubborn)
    _, _, timed_out = fpga.sh_split_timed(["sudo", "-n", "fpgas-verify"], 1)
    assert timed_out is True
    assert events == [("start", "sudo"), "TERM", "KILL"]


def test_one_that_stops_on_sigterm_is_not_killed(monkeypatch):
    events = []

    class Polite:
        def __init__(self, args, **kw):
            self.calls = 0

        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                raise fpga.subprocess.TimeoutExpired("x", timeout)
            return "{}", "stopped"

        def terminate(self):
            events.append("TERM")

        def kill(self):
            events.append("KILL")
    monkeypatch.setattr(fpga.subprocess, "Popen", Polite)
    assert fpga.sh_split_timed(["fpgas-verify"], 1) == ("{}", "stopped", True)
    assert events == ["TERM"]


def test_the_document_is_kept_whole_as_evidence(monkeypatch):
    res = _probe_with(monkeypatch, IDENTITY_P48.read_text(), "")
    assert res["document"] == json.loads(IDENTITY_P48.read_text())
    assert res["document"]["boards"][0]["variant"] == "cle-215+"


def test_identify_is_given_sixty_seconds(monkeypatch):
    seen = []
    monkeypatch.setattr(fpga, "sh", lambda args, timeout=15: "/usr/bin/fpgas-verify")
    monkeypatch.setattr(fpga, "sh_split_timed",
                        lambda args, timeout=15: (seen.append(timeout), ("", "", False))[1])
    monkeypatch.setattr(fpga.os, "geteuid", lambda: 0)
    fpga.identity_probe()
    fpga.identity_probe(3)
    assert seen == [60, 120]


@pytest.mark.parametrize(("value", "is_nested"), [
    ("/run/fpgas-online/identity-7.json", True), ("", False), (None, False)])
def test_the_marker_counts_only_when_it_is_not_empty(monkeypatch, value, is_nested):
    """Contract 22."""
    if value is None:
        monkeypatch.delenv("FPGAS_VERIFY_IDENTITY", raising=False)
    else:
        monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", value)
    assert fpga.nested() is is_nested


def test_an_empty_marker_is_no_marker_through_sudo(monkeypatch):
    assert _identify_argv(monkeypatch, 1000, "") == [
        ["sudo", "-n", "fpgas-verify", "--identify"]]


def test_recovering_a_cynthion_is_refused_inside_fpgas_verify(monkeypatch, capsys):
    monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", "/run/fpgas-online/identity-7.json")
    monkeypatch.setattr(fpga, "cynthion_offline_probe",
                        lambda **k: pytest.fail("the analyzer was driven"))
    monkeypatch.setattr(fpga.sys, "argv", ["fpga.py", "--recover-cynthion"])
    with pytest.raises(SystemExit) as exc:
        fpga.main()
    assert exc.value.code == 2
    assert "not recovered" in capsys.readouterr().out


@pytest.mark.parametrize(("restored", "rc", "said"), [
    (True, 0, "cynthion: back in gateware mode"),
    (False, 1, "cynthion: did not come back")])
def test_the_recovery_collect_names_is_a_command(monkeypatch, capsys, restored, rc, said):
    """collect and the module tell people to run `rpi-hwid fpga
    --recover-cynthion`; it was an unrecognised argument."""
    from rpi_hwid import cli
    monkeypatch.setattr(fpga, "cynthion_offline_probe",
                        lambda recover=False: {"restored": restored} if recover else {})
    monkeypatch.setattr(fpga, "collect_fpga", lambda *a, **k: pytest.fail("collected"))
    assert cli.main(["fpga", "--recover-cynthion"]) == rc
    assert capsys.readouterr().out.strip() == said


def test_the_cli_recovery_is_refused_inside_fpgas_verify(monkeypatch, capsys):
    from rpi_hwid import cli
    monkeypatch.setenv("FPGAS_VERIFY_IDENTITY", "/run/fpgas-online/identity-7.json")
    monkeypatch.setattr(fpga, "cynthion_offline_probe",
                        lambda **k: pytest.fail("the analyzer was driven"))
    assert cli.main(["fpga", "--recover-cynthion"]) == 2
    assert "not recovered" in capsys.readouterr().out


def test_a_command_that_outlives_sudos_sigkill_is_let_go(monkeypatch):
    """SIGKILL to sudo leaves its child running, the pipes held open: a
    plain communicate() would wait for the child's own exit (17 s on p47)."""
    events = []

    class Pipe:
        def close(self):
            events.append("closed")

    class Clinging:
        stdout, stderr = Pipe(), Pipe()

        def __init__(self, args, **kw):
            pass

        def communicate(self, timeout=None):
            events.append(("wait", timeout))
            raise fpga.subprocess.TimeoutExpired("x", timeout)

        def terminate(self):
            events.append("TERM")

        def kill(self):
            events.append("KILL")
    monkeypatch.setattr(fpga.subprocess, "Popen", Clinging)
    out, err, timed_out = fpga.sh_split_timed(["sudo", "-n", "fpgas-verify", "--identify"], 7)
    assert (out, err, timed_out) == (
        "", "fpgas-verify did not exit after SIGKILL to sudo", True)
    assert events == [("wait", 7), "TERM", ("wait", 5), "KILL", ("wait", 5),
                      "closed", "closed"]



def test_from_report_lists_only_what_was_taken_from_the_report():
    """A field whose live value stood was not taken from the report, and one
    the report did not give was not either."""
    boards = [{"kind": "arty", "serial": "210319B301DE", "flash_jedec": "0x012018",
               "how": "a"}]
    _merged(boards, {"kind": "arty", "serial": "210319B301DE", "flash_jedec": "0x012018",
                     "flash_uid": "ab", "flash_uid_state": "read",
                     "from_report": ["flash_jedec", "flash_uid", "flash_uid_state",
                                     "flash_sfdp"]})
    assert boards[0]["from_report"] == ["flash_uid", "flash_uid_state"]
    assert boards[0]["flash_uid"] == "ab"


def test_a_compute_module_5_is_read_as_the_pi_5_family(fake_root):
    """Its model has no "Pi 5" in it; the device tree's compatible names the
    SoC (mithro/rpi-hwid issue #81: no label could be drawn for a CM5)."""
    _w(fake_root, "/proc/device-tree/model", "Raspberry Pi Compute Module 5 Lite Rev 1.0\0")
    _w(fake_root, "/proc/device-tree/compatible", "raspberrypi,5-compute-module\0brcm,bcm2712\0")
    d = probe.collect()
    assert d["pi5"] is True
    assert d["rtc_batt_v"] == 3.26
    assert d["fan_dt"] == "okay"
    s = probe.verdict(d)["summary"]
    assert (s["fan"], s["rtc_battery"]) == (True, True)


def test_the_pmic_is_asked_as_the_user_before_sudo(fake_root, monkeypatch):
    calls = []

    def sh(args, timeout=15):
        calls.append(args)
        if args == ["vcgencmd", "pmic_read_adc"]:
            return "EXT5V_V volt(24)=5.10000000V\nBATT_V volt(25)=0.00300000V\n"
        return ""
    monkeypatch.setattr(probe, "sh", sh)
    d = probe.collect()
    assert d["rtc_batt_v"] == 0.003
    assert ["sudo", "-n", "vcgencmd", "pmic_read_adc"] not in calls
    assert probe.verdict(d)["summary"]["rtc_battery"] is False


def test_an_unread_rtc_battery_is_unread_not_absent(fake_root, monkeypatch):
    """No passwordless sudo and no answer as the user: the voltage is not
    known, so the summary says null (and the label asks for it) rather than
    claiming there is no battery."""
    calls = []
    monkeypatch.setattr(probe, "sh", lambda args, timeout=15: calls.append(args) or "")
    d = probe.collect()
    assert ["vcgencmd", "pmic_read_adc"] in calls
    assert ["sudo", "-n", "vcgencmd", "pmic_read_adc"] in calls, "never a sudo that can prompt"
    assert d["rtc_batt_v"] is None
    v = probe.verdict(d)
    assert v["summary"]["rtc_battery"] is None
    assert any(e.startswith("RTC battery: not read") for e in v["evidence"])


def test_a_compute_module_draws_no_power_class_from_the_usb_c_fields(fake_root):
    """Its 5 V comes through the carrier: max_current 3000 would otherwise
    read as "a GPIO-fed HAT or a 3 A USB-C splitter", which it cannot be."""
    _w(fake_root, "/proc/device-tree/model", "Raspberry Pi Compute Module 5 Lite Rev 1.0\0")
    _w(fake_root, "/proc/device-tree/compatible", "raspberrypi,5-compute-module\0brcm,bcm2712\0")
    d = probe.collect()
    assert d["compute_module"] is True
    assert d["max_current_ma"] == 3000
    v = probe.verdict(d)
    assert not any(e.startswith("USB-C as the firmware sees it") for e in v["evidence"])
    assert any(e.startswith("Compute Module: 5 V comes through the carrier") and
               "5 V input 5.34 V" in e for e in v["evidence"])
    assert v["power"].startswith("a Compute Module is powered through its carrier")
    assert v["summary"]["power_class"] == "undetermined"


def test_a_pi_5_is_no_compute_module(fake_root):
    d = probe.collect()
    assert d["compute_module"] is False
    assert any(e.startswith("USB-C as the firmware sees it") for e in probe.verdict(d)["evidence"])


def test_sudo_is_tried_when_the_plain_answer_lacks_the_battery_line(fake_root, monkeypatch):
    def sh(args, timeout=15):
        if args == ["vcgencmd", "pmic_read_adc"]:
            return "EXT5V_V volt(24)=5.10000000V"
        if args == ["sudo", "-n", "vcgencmd", "pmic_read_adc"]:
            return "EXT5V_V volt(24)=5.10000000V\nBATT_V volt(25)=3.10000000V\n"
        return ""
    monkeypatch.setattr(probe, "sh", sh)
    assert probe.collect()["rtc_batt_v"] == 3.1


def test_an_unread_5v_input_is_not_printed_as_zero_volts(fake_root, monkeypatch):
    monkeypatch.setattr(probe, "sh", lambda args, timeout=15: "")
    v = probe.verdict(probe.collect())
    assert any("5 V input not read" in e for e in v["evidence"])
    assert not any("0.00 V" in e for e in v["evidence"])


def _cm5(root):
    _w(root, "/proc/device-tree/model", "Raspberry Pi Compute Module 5 Lite Rev 1.0\0")
    _w(root, "/proc/device-tree/compatible", "raspberrypi,5-compute-module\0brcm,bcm2712\0")


def _bus_scans(monkeypatch):
    """Record every attempt to bring up or scan a header bus."""
    seen = []
    monkeypatch.setattr(probe, "id_bus_scan",
                        lambda bus, enable=None: seen.append(("id", bus, enable)) or ({}, True))
    monkeypatch.setattr(probe, "user_bus_scan",
                        lambda bus, enable=None: seen.append(("user", bus, enable)) or ([], True))
    return seen


def test_a_compute_modules_header_buses_are_left_alone(fake_root, monkeypatch):
    """GPIO2/GPIO3 are the JTAG wires to an Acorn on a Compute Blade
    (mithro/rpi-hwid issue #83): no dtparam, no open, no scan, by default."""
    _cm5(fake_root)
    seen = _bus_scans(monkeypatch)
    d = probe.collect()
    assert seen == []
    assert d["header_buses_skipped"] == "compute-module"
    assert d["header_buses_read"] == {}
    assert d["header_i2c"] is None
    v = probe.verdict(d)
    assert v["header"] == ["Compute Module: the carrier's header pins were not scanned"]
    assert any(e.startswith("header buses left alone") for e in v["evidence"])
    assert not any("could not be read" in e for e in v["evidence"])
    assert v["summary"]["header"] == []


def test_a_compute_modules_header_buses_are_scanned_on_request(fake_root, monkeypatch):
    _cm5(fake_root)
    seen = _bus_scans(monkeypatch)
    d = probe.collect(user_bus=True)
    assert [s[0] for s in seen] == ["id", "user"]
    assert d["header_buses_skipped"] is None
    assert d["header_buses_read"] == {"id": True, "user": True}


def test_a_pi_5_is_scanned_as_before(fake_root, monkeypatch):
    seen = _bus_scans(monkeypatch)
    d = probe.collect()
    assert [s[0] for s in seen] == ["id", "user"]
    assert d["header_buses_skipped"] is None
    seen.clear()
    d = probe.collect(user_bus=False)
    assert [s[0] for s in seen] == ["id"], "--pi-only: the ID bus, never GPIO2/3"
    assert d["header_buses_read"] == {"id": True, "user": False}


@pytest.mark.parametrize(("argv", "want"), [
    ([], None), (["--json"], None), (["--user-bus"], True), (["--no-user-bus", "--json"], False)])
def test_main_passes_the_bus_switches(monkeypatch, capsys, argv, want):
    got = []
    monkeypatch.setattr(probe, "verdict", lambda d: {"header": [], "evidence": [], "power": ""})
    monkeypatch.setattr(probe, "headline", lambda d: "x")
    monkeypatch.setattr(probe.sys, "argv", ["probe.py", *argv])
    d_iter = {"interfaces": [], "usb_net": []}
    monkeypatch.setattr(probe, "collect",
                        lambda user_bus=None: got.append(user_bus) or dict(d_iter))
    probe.main()
    assert got == [want]


# A redefinition the embedded script already carries, each checked to leave
# its callers working: `main` is skipped when embedded; the others are
# follow-ups, not crashes (fpga's sh lacks probe's run_bounded hang guard).
KNOWN_REDEFINED = {"main", "sh", "describe", "flash_uid_from_raw"}


def test_no_module_in_the_host_script_replaces_another_ones_function():
    """collect sends one script: probe.py, then the modules it was asked for,
    run as one file, so a later module's function silently replaces an
    earlier one of the same name. fpga.py's header_gpiochip(chips) once did
    that to probe.py's header_gpiochip(bus), and every --jtag read failed
    with "'HeaderBus' object is not iterable"."""
    import ast

    from rpi_hwid import collect

    script = collect.probe_source(
        fpga=True, jtag=True, tinytapeout=True, esp32=True,
        esp32_radio=["x"], esp32_gps=["x"], sdr=True)
    first, clashes = {}, set()
    for node in ast.parse(script).body:
        if not isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            continue
        if node.name in first and ast.dump(first[node.name]) != ast.dump(node):
            clashes.add(node.name)
        first.setdefault(node.name, node)
    assert clashes - KNOWN_REDEFINED == set()
