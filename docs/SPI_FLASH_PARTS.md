# The SPI flash part database

`src/rpi_hwid/spi_flash_parts.json` lists every SPI NOR part in flashrom's and
Linux's chip tables, keyed on the three-byte JEDEC id the part answers to RDID
(9Fh). `rpi_hwid.spi_flash_parts` reads it, and the label generator names a
flash from it wherever its own hand-written tables have no entry (see
[LABELS.md](LABELS.md#the-flash-part)). It ships inside the package and needs
only the standard library.

## What is in it

387 JEDEC ids, 644 part names, about 60 KB (7 KB compressed). Each id maps to
one row per name a source gives a part at that id:

```json
"c84016": [
 {"name":"GD25Q32","vendor":"GigaDevice","size":4194304,"src":["flashrom","linux"]},
 {"name":"GD25Q32B","vendor":"GigaDevice","size":4194304,"src":["flashrom"]}
]
```

- `name` — the part number, upper case. flashrom's "A/B" and "A(B)" forms are
  split into separate names; the text after a space, an underscore or a hyphen
  (a sector layout, an ordering code, flashrom's own disambiguation) is dropped.
  A `.` is flashrom's wildcard for a letter it leaves open, and is kept.
- `vendor` — as the source writes it.
- `size` — bytes, where the source gives one. flashrom sometimes gives less
  than the part holds (only the first 16 MiB of an S25FL256S), so where rows
  disagree `size()` returns nothing and the label falls back to the id's own
  capacity byte.
- `ext` — the RDID bytes after the third, hex, where the source keys on them:
  Linux's six-byte ids and flashrom's big-Spansion probe. Given the bytes a chip
  answered, `parts()` drops the rows whose own bytes disagree.
- `src` — `flashrom`, `linux`, or both.

Left out: parts not probed by RDID, parts behind a JEP106 continuation code
(26 in flashrom), and Linux entries with no name (26, SFDP-only), each counted
under `_skipped` in the file. Nothing a label does not use is kept — no
opcodes, page sizes or erase layouts.

## Where it comes from

| source | tag | commit | licence |
|---|---|---|---|
| [flashrom](https://github.com/flashrom/flashrom): `include/flashchips.h`, `flashchips.c` and the `flashchips/*.c` it includes | v1.8.0 | `90b6b4376c7480a223e7bb5642e7116315ac6d09` | GPL-2.0-or-later |
| [Linux](https://github.com/torvalds/linux): `drivers/mtd/spi-nor/*.c`, the manufacturer tables its Makefile builds | v7.2 | `8d3ae59288f1e7d58d76558a6ee96d533bc5019f` | GPL-2.0-only |

The generator, `tools/spi_flash_parts.py`, is adapted from LiteSPI's
[`tools/spi_nor_config_generator`](https://github.com/litex-hub/litespi/tree/feature/module-generator-overrides/tools/spi_nor_config_generator)
(branch `feature/module-generator-overrides`, commit
`7a1d9271e91368bc4fbb737e6bb66a3d474719f2`, BSD-2-Clause, its notice kept). It
keeps that tool's sources, its name splitting and its id packing. It does not
keep its method: LiteSPI rewrites flashrom's C into Python and `eval()`s it, and
cuts Linux's arrays into a C program built against json-c — and both have broken
against their upstreams (flashrom split `flashchips.c` per vendor, Linux moved to
`SNOR_ID()`). This reads the three fields a label uses out of the source text
with regular expressions and compiles and evaluates nothing. OpenOCD's table,
LiteSPI's third source, is not read: its names are abbreviated (`mac 25l6405`),
which LiteSPI patches OpenOCD to repair, and it says it was taken from Linux's.

## Regenerating it

```
uv run tools/spi_flash_parts.py                  # fetch the pinned files, rewrite the JSON
uv run tools/spi_flash_parts.py --check          # exit 1 with a diff if it would change
uv run tools/spi_flash_parts.py --cache tmp/spi  # keep the fetched files for another run
```

It fetches only the files above, at the pinned commits, from
raw.githubusercontent.com. To move to a newer flashrom or Linux, change the tag
and commit in `SOURCES` at the top of the script, regenerate, and read the diff:
a name that changes on a label has to be justified. It is not run in CI.

A part that is in neither table does not go in this file, which is only ever
generated. It goes into `JEDEC_PART` in `src/rpi_hwid/labels.py` with the
datasheet that gives its id.

## Licence

The file holds facts — which id a part answers, its names, vendor and size —
and no source code. Whether a list of such facts carries its sources' copyright
is not settled, so it is distributed under the stricter of their licences,
GPL-2.0-only, and `debian/copyright` says so in its own stanza. It is a data
file read at run time; the code that reads it is Apache-2.0 like the rest of the
package.

## Using it

```python
from rpi_hwid import spi_flash_parts

spi_flash_parts.name(0xC84016)                # 'GD25Q32x'
spi_flash_parts.vendor(0xC84016)              # 'GigaDevice'
spi_flash_parts.size(0xC84016)                # 4194304
spi_flash_parts.parts(0x010219, "0x4d0181")   # the FS-S rows, and those keyed on nothing
spi_flash_parts.family(["W25Q32", "W25Q32BV", "W25Q32JV"])   # 'W25Q32xx'
```

Nothing in it knows about a board, so any flash reader in the package can name
its chip through it, behind a hand-written table of its own that wins where it
has an entry.
