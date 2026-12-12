"""The rpi-hwid command line.

    rpi-hwid probe [--json] [--fpga] [--jtag] [--flash] [--tinytapeout] [--no-stop-service]
                                                          on a Pi: what is this?
    rpi-hwid fpga [--json] [--jtag] [--flash] [--force-offline] [--recover-cynthion]
                                                          on a Pi: which FPGA board?
    rpi-hwid tinytapeout [--json] [--no-repl] [--no-stop-service]
                                                          on a Pi: which Tiny Tapeout board?
    rpi-hwid esp32 [--json] [--read PORT…] [--radio PORT…] [--gps PORT…]
                                                          on a Pi: which ESP32s are on USB?
    rpi-hwid collect --out DIR [-J JUMP] [--fpga] [--tinytapeout] [--sdr] [--no-stop-service] HOST…
                                                          over ssh: one JSON per host
    rpi-hwid tasmota --sheet CSV --site NAME=OCTET --out DIR
                                                          over HTTP, read-only: Tasmota plugs
    rpi-hwid labels --data DIR --out labels.pdf           print-ready labels from that data
    rpi-hwid labels --this-host [--out labels.pdf]        on a Pi: this host's labels
    rpi-hwid label-input --from PROBE_JSON | --pi-only [--user-bus] | --this-host [--host NAME]
                                                          the labels' versioned input document
    rpi-hwid name --netv2 DNA… | --arty SERIAL… | --cynthion UID…
                                                          the derived board names
    rpi-hwid revision CODE…                               decode Pi revision codes
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
from pathlib import Path
from typing import Any

from rpi_hwid import names, revision
from rpi_hwid.collect import BASE_TIMEOUT, DEFAULT_USERS


def fpga_module_pins() -> str:
    """The default JTAG harness, imported late: fpga is a standalone probe."""
    from rpi_hwid import fpga

    return fpga.HARNESS_PINS

# The Tiny Tapeout module stops the service holding a demo board's port for
# the length of its read, and starts it again after -- only fpgas-tt.service
# and only on a Raspberry Pi. This flag is the way to have it leave that alone.
NO_STOP_SERVICE_HELP = (
    "leave a service that holds a demo board's port running and say who has it,"
    " instead of stopping it for the read (only ever fpgas-tt.service, on a Pi)")


def cmd_probe(args: argparse.Namespace) -> int:
    from rpi_hwid import probe

    try:
        doc = probe.collect()
    except probe.ProbeError as exc:
        print(f"probe: {exc}", file=sys.stderr)
        return 1
    doc["verdict"] = probe.verdict(doc)
    if args.fpga or args.jtag:
        from rpi_hwid import fpga

        fpga.merge_fpga(doc, fpga.collect_fpga(args.jtag, args.flash))
    if args.tinytapeout:
        from rpi_hwid import tinytapeout

        tinytapeout.merge_tinytapeout(
            doc, tinytapeout.collect_tinytapeout(take_port=not args.no_stop_service))
    if args.sdr or args.sdr_open:
        from rpi_hwid import sdr

        sdr.merge_sdr(doc, sdr.collect_sdr(args.sdr_open))
    if args.json:
        print(json.dumps(doc, indent=1))
        return 0
    print(probe.headline(doc))
    v = doc["verdict"]
    for h in v["header"]:
        print("  header : " + h)
    for e in v["evidence"]:
        print("  signal : " + e)
    print("  power  : " + v["power"])
    if "fpga" in v:
        from rpi_hwid import fpga

        fpga.describe(v["fpga"])
    if "tinytapeout" in v:
        from rpi_hwid import tinytapeout

        tinytapeout.describe(v["tinytapeout"])
    if "sdr" in v:
        from rpi_hwid import sdr

        sdr.sdr_describe(v["sdr"])
    for i in doc["interfaces"]:
        if i["onboard"]:
            print(f"  onboard: {i['kind']:6s} {i['mac']}  {i['driver']}")
    for u in doc["usb_net"]:
        print(f"  usb net: {u['vidpid']} {u['manufacturer'] or ''} {u['product'] or ''}"
              f"  {u['mac']}  {u['kind']}")
    return 0


def cmd_fpga(args: argparse.Namespace) -> int:
    from rpi_hwid import fpga

    if args.recover_cynthion:
        # the way home for an analyzer left in Apollo mode, which collect
        # and the module itself tell people to run as this command -- not
        # inside an outer fpgas-verify, which is using the boards
        if fpga.nested():
            print(f"cynthion: not recovered: {fpga.IDENTITY_ENV} is set, so an outer "
                  "fpgas-verify is using the boards")
            return 2
        res = fpga.cynthion_offline_probe(recover=True)
        print("cynthion: %s" % ("back in gateware mode" if res.get("restored")
                                else res.get("error") or "did not come back"))
        return 0 if res.get("restored") else 1
    f = fpga.collect_fpga(args.jtag, args.flash, args.force_offline, args.pins, args.soc)
    if args.json:
        print(json.dumps(f, indent=1))
    else:
        fpga.describe(f["boards"])
    return 0


def cmd_tinytapeout(args: argparse.Namespace) -> int:
    from rpi_hwid import tinytapeout

    t = tinytapeout.collect_tinytapeout(repl=not args.no_repl,
                                        take_port=not args.no_stop_service)
    if args.json:
        print(json.dumps(t, indent=1))
    else:
        tinytapeout.describe(t["boards"])
    return 0


def cmd_esp32(args: argparse.Namespace) -> int:
    from rpi_hwid import esp32

    e = esp32.collect_esp32(args.read or ())
    if args.radio:
        from rpi_hwid import esp32_radio

        reads = esp32_radio.collect_radios(args.radio)
        # through the document's shape, which shares e's device dicts
        esp32_radio.merge_radios(esp32.merge_esp32({}, e), reads)
        e["radio_reads"] = reads
    if args.gps:
        from rpi_hwid import esp32_gps

        gps_reads = esp32_gps.collect_gps(args.gps)
        esp32_gps.merge_gps(esp32.merge_esp32({}, e), gps_reads)
        e["gps_reads"] = gps_reads
    if args.json:
        print(json.dumps(e, indent=1))
    else:
        esp32.describe(e)
        if args.radio:
            esp32_radio.describe(reads)
        if args.gps:
            esp32_gps.describe_gps(gps_reads)
    return 0


def _seconds(text: str) -> int:
    """--timeout's value: a whole number of seconds, and some time at all."""
    try:
        secs = int(text)
    except ValueError:
        secs = 0
    if secs <= 0:
        raise argparse.ArgumentTypeError(f"wants a whole number of seconds above 0, not {text!r}")
    return secs


def cmd_collect(args: argparse.Namespace) -> int:
    from rpi_hwid.collect import collect, esp32_reads, offline_read_problem, resolve_host

    try:
        # checked before anything is probed, so a mistyped host costs nothing
        esp32_reads(args.hosts, args.esp32_read or ())
        esp32_reads(args.hosts, args.esp32_radio or (), "--esp32-radio")
        esp32_reads(args.hosts, args.esp32_gps or (), "--esp32-gps")
        offline = {resolve_host(args.hosts, h, "--force-offline")
                   for h in args.force_offline or ()}
        sdr_open = {resolve_host(args.hosts, h, "--sdr-open") for h in args.sdr_open or ()}
        no_user_bus = {resolve_host(args.hosts, h, "--no-user-bus")
                       for h in args.no_user_bus or ()}
        tt_rom = {resolve_host(args.hosts, h, "--read-tt-rom") for h in args.read_tt_rom or ()}
    except ValueError as exc:
        print(f"rpi-hwid collect: {exc}", file=sys.stderr)
        return 2
    results = collect(
        args.hosts, args.out, users=tuple(args.users.split(",")), jump=args.jump,
        fpga=args.fpga, jtag_hosts=tuple(args.jtag or ()), flash_hosts=tuple(args.flash or ()),
        workers=args.workers, tinytapeout=args.tinytapeout,
        take_port=not args.no_stop_service,
        esp32=args.esp32, esp32_read=tuple(args.esp32_read or ()),
        esp32_radio=tuple(args.esp32_radio or ()),
        force_offline_hosts=tuple(sorted(offline)),
        esp32_gps=tuple(args.esp32_gps or ()), sdr=args.sdr,
        sdr_open_hosts=tuple(sorted(sdr_open)),
        base_timeout=args.timeout,
        no_user_bus_hosts=tuple(sorted(no_user_bus)),
        read_tt_rom_hosts=tuple(sorted(tt_rom)),
    )
    failed = 0
    for r in results:
        if r.ok and r.doc is not None:
            s = r.doc.summary
            boards = ", ".join(b.identity or b.kind for b in s.fpga)
            tts = ", ".join(b.shuttle or b.chip or "?" for b in s.tinytapeout)
            esps = ", ".join(d.get("mac") or "?" for d in
                             r.doc.evidence.get("verdict", {}).get("esp32") or ())
            radios = ", ".join(x.kind for x in s.sdr)
            header = "not read" if s.header is None else list(s.header) or "bare"
            print(f"  {r.host}: {s.model}; header {header}; "
                  f"power {s.power_class or 'not read'}" + (f"; fpga {boards}" if boards else "")
                  + (f"; tinytapeout {tts}" if tts else "")
                  + (f"; esp32 {esps}" if esps else "")
                  + (f"; sdr {radios}" if radios else ""))
            problem = offline_read_problem(r.doc) if r.host in offline else None
            if problem:
                failed += 1
                print(f"  {r.host}: FAILED --force-offline: {problem}")
        else:
            failed += 1
            print(f"  {r.host}: FAILED ({r.error})")
    print(f"{len(results) - failed} of {len(results)} host(s) written to {args.out}")
    return 1 if failed else 0


def cmd_name(args: argparse.Namespace) -> int:
    if args.netv2:
        for dna in args.netv2:
            print(f"{names.netv2_name(dna)}  {names.normalise_dna(dna)}")
    if args.cynthion:
        for uid in args.cynthion:
            print(f"{names.cynthion_name(uid)}  {names.normalise_dna(uid)}")
    if args.arty:
        pinned = json.loads(Path(args.names).read_text()) if args.names else None
        for serial, name in names.arty_names(args.arty, pinned).items():
            if serial in args.arty:
                print(f"{name}  {serial}")
    return 0


def header_as_read(header: list[str] | None, d: dict[str, Any],
                   user_bus: bool) -> list[str] | None:
    """The header as far as it was read, or None where it was not (contract
    17): the firmware's reading of a HAT EEPROM (/proc/device-tree/hat)
    settles it; otherwise a header bus that should have been read and was
    not -- the ID bus that did not come up, the user bus with --user-bus
    when it did not -- leaves the header not read, whatever the other bus
    found; and without --user-bus an empty header is not read either, since
    a HAT known only by its chips there (a Waveshare PoE HAT (B)) would be
    missed and "HAT none" printed on its Pi."""
    buses = d.get("header_buses_read") or {}
    if d.get("header_buses_skipped") and not d.get("hat_fw"):
        # A Compute Module: the carrier's header pins were left alone, so a
        # HAT on a carrier that has a header was not looked for.
        return header or None
    if not buses or d.get("hat_fw"):
        return header             # no header to read, or the firmware read it
    if buses.get("id") is False or (user_bus and buses.get("user") is False):
        return None
    if not user_bus and not header:
        return None
    return header


def pi_only_label_input(host: str, user_bus: bool = False) -> dict[str, Any]:
    """This host's label input from the Pi alone: no FPGA, no Tiny Tapeout,
    and the header's user bus (GPIO2/3) left untouched unless `user_bus`
    (``--user-bus``) asks for it to be scanned too (docs/LABEL-INPUT.md
    lists what each reads and puts back). Raises probe.ProbeError, and
    returns no document, when a command that changes the host fails, the
    host is not left as it was found, or a header bus it reads cannot be
    read. sources.header_buses says this rpi-hwid reads the header buses
    that way (probe.HEADER_BUSES_AS_FOUND)."""
    from rpi_hwid import label_input, probe

    # no cameras: the site's pi-identified event has none, and the two
    # documents must agree (contract 25)
    d = probe.collect(user_bus=user_bus, cameras=False)
    d["verdict"] = probe.verdict(d)
    summary = dict(d["verdict"]["summary"])
    summary["header"] = header_as_read(summary.get("header"), d, user_bus)
    sources: dict[str, Any] = dict.fromkeys(summary, "rpi-hwid")
    sources["header_buses"] = d["header_buses"]
    return label_input.build(host, summary, sources)


def cmd_label_input(args: argparse.Namespace) -> int:
    from rpi_hwid import label_input, probe
    from rpi_hwid.model import ProbeDocument

    if args.user_bus and not args.pi_only:
        print("label-input: --user-bus goes with --pi-only", file=sys.stderr)
        return 2
    if args.pi_only:
        try:
            doc = pi_only_label_input(args.host or socket.gethostname(), args.user_bus)
        except probe.ProbeError as exc:
            # no document: one whose read went wrong, or that left the host
            # changed, is not printed as if it were whole (issue #91)
            print(f"label-input: {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(label_input.dumps(doc))
        return 0
    if args.this_host:
        # The document `labels --this-host` draws from, without the drawing:
        # a host installed with no labels dependencies (segno, reportlab)
        # can still say what its labels are, and another machine draw them.
        from rpi_hwid import this_host

        host = args.host or socket.gethostname()
        try:
            doc = this_host.label_input_document(host)
        except probe.ProbeError as exc:
            print(f"label-input: {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(label_input.dumps(doc))
        failed = doc["sources"].get("fpgas_verify_error")
        if failed:
            # as labels --this-host (contract 30): the document is printed,
            # with no boards in it, and the exit status says it is not whole
            print(f"{host}: the FPGA and Tiny Tapeout boards are not known: {failed}",
                  file=sys.stderr)
            return 1
        return 0
    path = Path(args.from_probe)
    try:
        # a probe document as `probe --json` or `collect` wrote it: from_json
        # skips a login banner before it, as load_collected does
        raw = ProbeDocument.from_json(path.stem, path.read_text()).evidence
        doc = label_input.from_probe(args.host or path.stem, raw)
        text = label_input.dumps(doc)
    except (OSError, ValueError, OverflowError) as exc:  # InputError is a ValueError
        print(f"{path}: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


def cmd_revision(args: argparse.Namespace) -> int:
    for code in args.codes:
        r = revision.decode_revision(code)
        print(f"{code}: Raspberry Pi {r.model}, {r.memory}, Rev {r.revision}, {r.soc}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rpi-hwid", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("probe", help="what this Pi wears and what powers it (run on the Pi)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fpga", action="store_true", help="also look for an FPGA board")
    p.add_argument("--jtag", action="store_true", help="also drive JTAG for idcode and DNA")
    p.add_argument("--flash", action="store_true",
                   help="also identify an Arty's SPI flash (reloads the FPGA)")
    p.add_argument("--tinytapeout", action="store_true",
                   help="also look for a Tiny Tapeout demo board (reads its REPL)")
    p.add_argument("--sdr", action="store_true",
                   help="also look for a software-defined radio (opens none)")
    p.add_argument("--sdr-open", action="store_true",
                   help="open the radios nothing holds, for what only an open radio "
                        "says (implies --sdr)")
    p.add_argument("--no-stop-service", action="store_true",
                   help=NO_STOP_SERVICE_HELP)
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("fpga", help="which FPGA board is attached (run on the Pi)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--jtag", action="store_true")
    p.add_argument("--flash", action="store_true")
    p.add_argument("--force-offline", action="store_true",
                   help="read a Cynthion's ECP5 TraceID, which ends its capture "
                        "and may drop power to its TARGET port")
    p.add_argument("--soc", action="store_true",
                   help="also read an fpgas.online SoC's ident and DNA over PCIe "
                        "BAR0, to check them against JTAG")
    p.add_argument("--recover-cynthion", action="store_true",
                   help="put a Cynthion left in Apollo mode by --force-offline back into "
                        "its gateware")
    p.add_argument("--pins", metavar="TDI:TDO:TCK:TMS",
                   help="the GPIO JTAG harness (default: the board's -- an Acorn on PCIe "
                        "is 2:3:4:14 on a Compute Module, 10:9:11:8 on a Pi 5 or 500; "
                        f"otherwise the NeTV2's {fpga_module_pins()})")
    p.set_defaults(func=cmd_fpga)

    p = sub.add_parser("tinytapeout",
                       help="which Tiny Tapeout demo board is on USB (run on the Pi)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-repl", action="store_true",
                   help="stop at the USB tree; do not read the board's REPL")
    p.add_argument("--no-stop-service", action="store_true",
                   help=NO_STOP_SERVICE_HELP)
    p.set_defaults(func=cmd_tinytapeout)

    p = sub.add_parser("collect", help="probe hosts over ssh, one JSON file each")
    p.add_argument("hosts", nargs="+", help="host or user@host")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("-J", "--jump", help="ssh jump host")
    p.add_argument("--users", default=",".join(DEFAULT_USERS),
                   help="login names to try in order (default: you, then pi)")
    p.add_argument("--fpga", action="store_true", help="append the FPGA module on every host")
    p.add_argument("--jtag", action="append", metavar="HOST",
                   help="drive JTAG on this host (implies --fpga for it)")
    p.add_argument("--flash", action="append", metavar="HOST",
                   help="identify the Arty flash on this host (reloads the FPGA)")
    p.add_argument("--force-offline", action="append", metavar="HOST",
                   help="read the ECP5 TraceID of the Cynthion on this host (stops its "
                        "capture for a few seconds and may drop power to its TARGET port)")
    p.add_argument("--tinytapeout", action="store_true",
                   help="append the Tiny Tapeout module on every host")
    p.add_argument("--no-user-bus", action="append", metavar="HOST",
                   help="leave the header's user bus (GPIO2/3) alone on this host: pins "
                        "wired to the board under test, or held by another program")
    p.add_argument("--read-tt-rom", action="append", metavar="HOST",
                   help="read the Tiny Tapeout chip ROM on this host where the board's SDK "
                        "would not (a TT04): selects project 0 and drives ui_in, then "
                        "enables again the project the SDK had enabled. Not put back: the "
                        "last value on ui_in, a clock set by hand, and a project the SDK "
                        "does not know it had enabled, which the board's line then says "
                        "(implies --tinytapeout)")
    p.add_argument("--no-stop-service", action="store_true",
                   help=NO_STOP_SERVICE_HELP)
    p.add_argument("--esp32", action="store_true",
                   help="append the ESP32 module on every host (the USB tree only)")
    p.add_argument("--esp32-read", action="append", metavar="HOST=PORT",
                   help="reset the ESP32 on PORT of HOST into its bootloader and read "
                        "its chip, flash and eFuse (disruptive; implies --esp32 there)")
    p.add_argument("--esp32-radio", action="append", metavar="HOST=PORT",
                   help="reset the 433 MHz node on PORT of HOST and ask its firmware which "
                        "radio it drives (disruptive; implies --esp32 there)")
    p.add_argument("--esp32-gps", action="append", metavar="HOST=PORT",
                   help="ask the GPS node on PORT of HOST which receiver its firmware "
                        "drives (no reset; implies --esp32 there)")
    p.add_argument("--sdr", action="store_true",
                   help="append the SDR module on every host (reads sysfs and a Pluto's "
                        "network IIO context; opens no radio)")
    p.add_argument("--sdr-open", action="append", metavar="HOST",
                   help="also open this host's radios that nothing holds (usdr, RTL2832U), for "
                        "what only an open radio says (implies --sdr for it)")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--timeout", type=_seconds, metavar="SECONDS", default=BASE_TIMEOUT,
                   help=f"each host's ssh timeout (default {BASE_TIMEOUT}), before the "
                        "time every --esp32-read, --esp32-radio and --esp32-gps of it may "
                        "take is added")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("esp32", help="which ESP32s are on USB (run on the Pi)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--read", action="append", metavar="PORT",
                   help="reset the ESP32 on PORT into its bootloader and read its chip, "
                        "flash and eFuse with the host's esptool (disruptive)")
    p.add_argument("--radio", action="append", metavar="PORT",
                   help="reset the 433 MHz node on PORT and ask its firmware which radio "
                        "it drives (disruptive)")
    p.add_argument("--gps", action="append", metavar="PORT",
                   help="ask the GPS node on PORT which receiver its firmware drives "
                        "(no reset)")
    p.set_defaults(func=cmd_esp32)

    sub.add_parser("tasmota", help="read Tasmota devices over HTTP, read-only "
                                   "(rpi-hwid tasmota -h)", add_help=False)

    sub.add_parser("labels", help="print-ready labels from collected data (rpi-hwid labels -h)",
                   add_help=False)

    p = sub.add_parser("label-input",
                       help="the labels' versioned input document (docs/LABEL-INPUT.md)")
    what = p.add_mutually_exclusive_group(required=True)
    what.add_argument("--from", dest="from_probe", metavar="PROBE_JSON",
                      help="a probe document (probe --json, or a file collect wrote)")
    what.add_argument("--pi-only", action="store_true",
                      help="probe this host's Pi facts only, never touching the FPGA, a "
                           "Tiny Tapeout board or the header's user bus (run on the Pi)")
    what.add_argument("--this-host", action="store_true",
                      help="what `labels --this-host` draws from: the Pi's facts and its "
                           "boards as fpgas-verify identifies them (run on the Pi; needs "
                           "none of the labels dependencies)")
    p.add_argument("--user-bus", action="store_true",
                   help="with --pi-only: also scan the header's user bus (GPIO2/3), "
                        "through /dev/i2c-1 or by driving the pins, and put the pins back "
                        "as they were; only when nothing else may be using those pins")
    p.add_argument("--host", help="the host it describes (default: the file's name, or "
                                  "this host's name with --pi-only and --this-host)")
    p.set_defaults(func=cmd_label_input)

    p = sub.add_parser("name", help="derived board names")
    p.add_argument("--netv2", nargs="*", metavar="DNA")
    p.add_argument("--cynthion", nargs="*", metavar="FLASH_UID")
    p.add_argument("--arty", nargs="*", metavar="SERIAL")
    p.add_argument("--names", help="JSON registry of Arty serial -> name to honour")
    p.set_defaults(func=cmd_name)

    p = sub.add_parser("revision", help="decode Raspberry Pi revision codes")
    p.add_argument("codes", nargs="+")
    p.set_defaults(func=cmd_revision)

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "labels":
        # its own argparse, with its own help; REMAINDER cannot carry options
        from rpi_hwid import labels

        return int(labels.main(argv[1:]))
    if argv and argv[0] == "tasmota":
        from rpi_hwid import tasmota

        return tasmota.main(argv[1:])
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
