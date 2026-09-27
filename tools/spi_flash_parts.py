#!/usr/bin/env python3
#
# Adapted from LiteSPI's tools/spi_nor_config_generator
# (https://github.com/litex-hub/litespi, branch feature/module-generator-overrides,
# commit 7a1d9271e91368bc4fbb737e6bb66a3d474719f2): pull_flashrom_data.py,
# linux_spi_nor_extract.py and spi_nor_cfg_gen.py.
#
# Copyright (c) 2020 Antmicro <www.antmicro.com>
# Copyright (c) 2026 Tim Ansell
# SPDX-License-Identifier: BSD-2-Clause
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""Regenerate the SPI NOR part database the label generator names flash from.

    uv run tools/spi_flash_parts.py                 # rewrite the committed JSON
    uv run tools/spi_flash_parts.py --check         # fail if it would change
    uv run tools/spi_flash_parts.py --cache tmp/spi # keep the fetched sources

Writes ``src/rpi_hwid/spi_flash_parts.json``: every SPI NOR part that
flashrom's and Linux's chip tables list, keyed on the three-byte JEDEC id
the part answers to RDID (9Fh), with every name that shares the id.

This is LiteSPI's SPI NOR config generator cut down to the one thing a label
needs. That generator pulls the same two tables (and OpenOCD's) to build
LiteX flash modules; it reads flashrom's by rewriting the C into Python and
eval()ing it, and Linux's by cutting the arrays out into a C program that is
compiled against json-c and run. Both have since broken against their
upstreams -- flashrom split flashchips.c into one file per vendor in 1.5,
and Linux replaced its INFO() macros with SNOR_ID() in 6.8 -- and neither
approach is wanted here: this reads the three fields a label uses (id, name,
size) out of the source text with regular expressions, compiles and
evaluates nothing, and needs only the standard library.

What is kept from it: the two sources and their pinning, flashrom's
"A/B" and "A(B)" name variants split into separate names
(``separate_names``), and ids packed the way RDID returns them. OpenOCD's
table is not read: its names are abbreviated ("mac 25l6405", "win
w25q32fv/jv"), which LiteSPI patches OpenOCD to repair, and its header says
the table was taken from Linux's in the first place.

Only generated data is committed. No flashrom or Linux source is copied into
the package; the facts taken from them -- which id a part answers, its name
and its size -- are recorded with the exact commit they came from, in the
JSON and in docs/LABELS.md, and debian/copyright carries a stanza for the
file. Not run in CI: the pins move only when someone moves them.
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parent / "src" / "rpi_hwid" / "spi_flash_parts.json"

# Each source at a tag, by the commit that tag names, so the file can be
# rebuilt byte for byte however the tag is later moved.
SOURCES = {
    "flashrom": {
        "url": "https://github.com/flashrom/flashrom",
        "tag": "v1.8.0",
        "commit": "90b6b4376c7480a223e7bb5642e7116315ac6d09",
        "raw": "https://raw.githubusercontent.com/flashrom/flashrom/{commit}/{path}",
        "files": "include/flashchips.h, flashchips.c and the flashchips/*.c it includes",
        "license": "GPL-2.0-or-later",
    },
    "linux": {
        "url": "https://github.com/torvalds/linux",
        "tag": "v7.2",
        "commit": "8d3ae59288f1e7d58d76558a6ee96d533bc5019f",
        "raw": "https://raw.githubusercontent.com/torvalds/linux/{commit}/{path}",
        "files": "drivers/mtd/spi-nor/*.c, the manufacturer tables its Makefile builds",
        "license": "GPL-2.0-only",
    },
}
LITESPI = {
    "url": "https://github.com/litex-hub/litespi",
    "branch": "feature/module-generator-overrides",
    "commit": "7a1d9271e91368bc4fbb737e6bb66a3d474719f2",
    "path": "tools/spi_nor_config_generator",
    "license": "BSD-2-Clause",
}

# Linux names its manufacturers in lower case; these are the names the
# datasheets use. Anything not here is capitalised.
LINUX_VENDOR = {
    "atmel": "Atmel", "eon": "Eon", "esmt": "ESMT", "everspin": "Everspin",
    "gigadevice": "GigaDevice", "intel": "Intel", "issi": "ISSI",
    "macronix": "Macronix", "micron": "Micron", "spansion": "Spansion",
    "sst": "SST", "st": "ST", "winbond": "Winbond", "xmc": "XMC",
}


def fetch(source: str, path: str, cache: Path | None) -> str:
    """One upstream file at its pinned commit, from the cache where kept."""
    s = SOURCES[source]
    local = cache / source / path if cache else None
    if local and local.exists():
        return local.read_text(encoding="utf-8")
    url = s["raw"].format(commit=s["commit"], path=path)
    with urllib.request.urlopen(url, timeout=60) as r:
        text: str = r.read().decode("utf-8")
    if local:
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_text(text, encoding="utf-8")
    return text


def strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
    return re.sub(r"//[^\n]*", " ", text)


def blocks(text: str) -> list[str]:
    """The outermost ``{ ... }`` groups of `text`, bodies only."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i + 1
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                out.append(text[start:i])
    return out


def field(body: str, name: str) -> str | None:
    """The value of ``.name = value`` at the top level of an entry."""
    m = re.search(r"(?<![\w.])\." + name + r"\s*=\s*(\"[^\"]*\"|[^,{}]+)", body)
    return m.group(1).strip() if m else None


def arith(expr: str, symbols: dict[str, int]) -> int:
    """A C integer expression of literals, symbols, * and +, and nothing
    else: flashrom writes sizes as ``8 * 1024``."""
    total = 0
    for term in expr.split("+"):
        value = 1
        for factor in term.split("*"):
            f = factor.strip().rstrip("uUlL")
            value *= symbols[f] if f in symbols else int(f, 0)
        total += value
    return total


def separate_names(raw: str) -> list[str]:
    """flashrom's "A/B" and "A(B)" name forms as separate part names -- the
    job of LiteSPI's separate_names(), done recursively so that the two can
    nest.

    "W25Q32BV/W25Q32CV/W25Q32DV" is three parts; "MX25L6405(D)" is
    MX25L6405 and MX25L6405D; "MX25L1605A/MX25L1606E(B)" gives all four; a
    short alternative after a slash replaces the same number of trailing
    characters ("W25Q16JV-IM/JM"). Anything after a space is a description
    ("S25FL256S Large Sectors"); a suffix after an underscore is flashrom's
    own way of keeping two entries apart ("W25Q32JV_M", "S25FL128S_UL"); and
    one after a hyphen is a sector layout or an ordering code
    ("S25FL127S-64kB", "W25Q64JV-.Q"). None of those is the part number. A
    "." is flashrom's wildcard for a letter it does not settle and is kept.
    """
    raw = raw.split(" ")[0]
    out: list[str] = []
    for alt in _split_top(raw, "/"):
        if out and len(alt) < len(out[0]) and "(" not in alt:
            alt = out[0][: len(out[0]) - len(alt)] + alt
        out.extend(_expand_parens(alt))
    names = []
    for name in out:
        name = re.split(r"[_-]", name)[0]
        if name and name not in names:
            names.append(name)
    return names


def _split_top(text: str, sep: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in text:
        depth += (ch == "(") - (ch == ")")
        if ch == sep and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return [p for p in parts if p]


def _expand_parens(name: str) -> list[str]:
    m = re.search(r"\(([^()]*)\)", name)
    if not m:
        return [name]
    head, tail = name[: m.start()], name[m.end():]
    options = ["", *m.group(1).split("/")]
    out = []
    for opt in options:
        out.extend(_expand_parens(head + opt + tail))
    return out


def flashrom_parts(cache: Path | None) -> tuple[list[dict], dict[str, int]]:
    header = fetch("flashrom", "include/flashchips.h", cache)
    symbols = {m.group(1): int(m.group(2), 16)
               for m in re.finditer(r"#define\s+(\w+)\s+(0x[0-9A-Fa-f]+)", header)}
    main = fetch("flashrom", "flashchips.c", cache)
    files = re.findall(r'#include\s+"(flashchips/[^"]+\.c)"', main)
    parts: list[dict] = []
    skipped = {"not SPI": 0, "not probed by RDID": 0, "continuation code": 0}
    for path in files:
        for body in blocks(strip_comments(fetch("flashrom", path, cache))):
            bus, probe = field(body, "bustype") or "", field(body, "probe") or ""
            if "BUS_SPI" not in bus:
                skipped["not SPI"] += 1
                continue
            if probe not in ("PROBE_SPI_RDID", "PROBE_SPI_RDID4", "PROBE_SPI_BIG_SPANSION"):
                skipped["not probed by RDID"] += 1
                continue
            manuf = symbols[field(body, "manufacture_id") or ""]
            model = symbols[field(body, "model_id") or ""]
            ext = None
            if probe == "PROBE_SPI_RDID":
                model &= 0xFFFF
            elif probe == "PROBE_SPI_RDID4":
                model, ext = model >> 8, "%02x" % (model & 0xFF)
            else:
                # bytes 1, 2, 4 and 5 of RDID; byte 3 is the 4Dh length
                model, ext = model >> 16, "4d%04x" % (model & 0xFFFF)
            if manuf > 0xFF:
                skipped["continuation code"] += 1
                continue
            size = arith(field(body, "total_size") or "0", symbols) * 1024
            vendor = (field(body, "vendor") or "").strip('"')
            for name in separate_names((field(body, "name") or "").strip('"')):
                parts.append({"jedec": (manuf << 16) | model, "ext": ext, "name": name,
                              "vendor": vendor, "size": size or None, "src": "flashrom"})
    return parts, skipped


SZ = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30}


def linux_parts(cache: Path | None) -> tuple[list[dict], dict[str, int]]:
    make = fetch("linux", "drivers/mtd/spi-nor/Makefile", cache)
    objs = re.findall(r"spi-nor-objs\s*[:+]?=\s*([^\n]+)", make)
    files = [o[:-2] + ".c" for line in objs for o in line.split() if o.endswith(".o")]
    parts: list[dict] = []
    skipped = {"no name": 0}
    for fname in files:
        text = strip_comments(fetch("linux", "drivers/mtd/spi-nor/" + fname, cache))
        vendor_of = {}
        for body in re.finditer(r"struct spi_nor_manufacturer \w+ = \{(.*?)\};", text, re.S):
            name, table = field(body.group(1), "name"), field(body.group(1), "parts")
            if name and table:
                vendor_of[table] = name.strip('"')
        for m in re.finditer(r"struct flash_info (\w+)\[\] = \{", text):
            vendor = vendor_of.get(m.group(1), "")
            vendor = LINUX_VENDOR.get(vendor, vendor.capitalize())
            (table,) = blocks(text[m.end() - 1:])[:1]
            for body in blocks(table):
                ids = re.search(r"\.id\s*=\s*SNOR_ID\(([^)]*)\)", body)
                name = field(body, "name")
                if not ids:
                    continue
                if not name:
                    skipped["no name"] += 1
                    continue
                raw = [int(b, 16) for b in ids.group(1).split(",")]
                size = field(body, "size")
                sz = re.fullmatch(r"SZ_(\d+)([KMG])", size or "")
                # the same clean-up as flashrom's: "w25q16jv-im/jm", "m25px32-s1"
                for part in separate_names(name.strip('"').upper()):
                    parts.append({
                        "jedec": (raw[0] << 16) | (raw[1] << 8) | raw[2],
                        "ext": bytes(raw[3:]).hex() or None, "name": part, "vendor": vendor,
                        "size": int(sz.group(1)) * SZ[sz.group(2)] if sz else None,
                        "src": "linux"})
    return parts, skipped


def build(cache: Path | None) -> dict:
    fr, fr_skipped = flashrom_parts(cache)
    lx, lx_skipped = linux_parts(cache)
    merged: dict[int, dict[tuple, dict]] = {}
    for p in fr + lx:
        key = (p["name"], p["ext"] or "", p["vendor"], p["size"] or 0)
        entry = merged.setdefault(p["jedec"], {}).setdefault(
            key, {k: p[k] for k in ("name", "vendor", "size", "ext")} | {"src": []})
        if p["src"] not in entry["src"]:
            entry["src"].append(p["src"])
    parts = {}
    for jedec in sorted(merged):
        rows = []
        for key in sorted(merged[jedec]):
            e = merged[jedec][key]
            row = {"name": e["name"], "vendor": e["vendor"]}
            if e["size"]:
                row["size"] = e["size"]
            if e["ext"]:
                row["ext"] = e["ext"]
            row["src"] = sorted(e["src"])
            rows.append(row)
        parts[f"{jedec:06x}"] = rows
    sources = {name: {k: v for k, v in s.items() if k != "raw"} for name, s in SOURCES.items()}
    return {
        "_comment": (
            "Generated by tools/spi_flash_parts.py from flashrom's and Linux's SPI NOR "
            "chip tables at the commits under _sources. Do not edit by hand: a part "
            "missing here is added to JEDEC_PART in src/rpi_hwid/labels.py with a "
            "datasheet citation, or upstream and regenerated. Keys are the three-byte "
            "JEDEC id RDID (9Fh) returns, in lower-case hex; each row is one part name "
            "that answers it, with ext the RDID bytes after the third where the source "
            "gives them and size in bytes."),
        "_generator": "uv run tools/spi_flash_parts.py",
        "_license": (
            "GPL-2.0-only. Facts only (ids, names, vendors, sizes), no source code; "
            "whether such facts carry their sources' copyright is not settled, so this "
            "file takes the stricter of the sources' licences. See debian/copyright."),
        "_derived_from": LITESPI,
        "_sources": sources,
        "_skipped": {"flashrom": fr_skipped, "linux": lx_skipped},
        "parts": parts,
    }


def dumps(doc: dict) -> str:
    """Indented at the top, one line per part: diffable and not bloated."""
    lines = ["{"]
    keys = list(doc)
    for i, k in enumerate(keys):
        comma = "," if i < len(keys) - 1 else ""
        if k != "parts":
            body = json.dumps(doc[k], indent=2, sort_keys=True).replace("\n", "\n  ")
            lines.append(f"  {json.dumps(k)}: {body}{comma}")
            continue
        lines.append('  "parts": {')
        ids = list(doc[k])
        for j, jedec in enumerate(ids):
            rows = ",\n".join("    " + json.dumps(r, separators=(",", ":"))
                              for r in doc[k][jedec])
            sep = "," if j < len(ids) - 1 else ""
            lines.append(f'   "{jedec}": [\n{rows}\n   ]{sep}')
        lines.append("  }" + comma)
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true",
                    help="regenerate and diff against the committed file")
    ap.add_argument("--cache", type=Path, help="directory to keep fetched sources in")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    text = dumps(build(args.cache))
    if args.check:
        old = args.out.read_text(encoding="utf-8")
        if old == text:
            print(f"{args.out} is current")
            return 0
        sys.stdout.writelines(difflib.unified_diff(
            old.splitlines(True), text.splitlines(True), str(args.out), "regenerated"))
        return 1
    args.out.write_text(text, encoding="utf-8")
    doc = json.loads(text)
    names = sum(len(v) for v in doc["parts"].values())
    print(f"{len(doc['parts'])} JEDEC ids, {names} part names, {len(text)} bytes -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
