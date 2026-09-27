"""The SPI NOR part database generated from flashrom's and Linux's tables."""

from __future__ import annotations

import pytest

from rpi_hwid import spi_flash_parts as db


def test_the_database_loads_and_records_where_it_came_from():
    doc = db.load()
    assert len(doc["parts"]) > 300
    # every source pinned to the commit its tag named when it was generated
    sources = db.sources()
    assert sources["flashrom"]["tag"] == "v1.8.0"
    assert sources["linux"]["tag"] == "v7.2"
    for s in sources.values():
        assert len(s["commit"]) == 40
        assert s["license"].startswith("GPL-2.0")
    assert doc["_derived_from"]["url"] == "https://github.com/litex-hub/litespi"


@pytest.mark.parametrize(("jedec", "names"), [
    # every flash id on the fleet's FPGA boards, and the parts each is
    # answered by: the NeTV2's Macronix, the Arty's two Spansion and Micron
    # parts, the Acorn's, the Cynthion's and the PCILeech card's Winbond
    (0xC22017, {"MX25L6405", "MX25L6405D", "MX25L6406E", "MX25L6408E",
                "MX25L6436E", "MX25L6445E", "MX25L6465E", "MX25L6473E", "MX25L6473F"}),
    (0x20BA18, {"MT25QL128", "N25Q128..3E", "N25Q128A13"}),
    (0xEF4016, {"W25Q32", "W25Q32BV", "W25Q32CV", "W25Q32DV", "W25Q32FV", "W25Q32JV"}),
    (0xC84016, {"GD25Q32", "GD25Q32B"}),
])
def test_the_fleets_flash_ids_are_all_in_it(jedec, names):
    assert {p.name for p in db.parts(jedec)} == names


def test_the_bytes_after_the_id_are_kept_where_a_source_gives_them():
    # Linux keys the Spansion S-family on all six RDID bytes; flashrom's
    # big-Spansion probe on bytes 1, 2, 4 and 5 -- the same parts
    by_ext = {(p.name, p.ext) for p in db.parts(0x010219) if p.ext}
    assert ("S25FL256S1", "4d0180") in by_ext
    assert ("S25FS256S1", "4d0181") in by_ext


def test_an_extended_id_narrows_the_parts_where_a_source_keyed_on_it():
    # an FS-S answer rules out every FL-S row that carries its own bytes
    names = {p.name for p in db.parts(0x010219, "0x4d0181")}
    assert "S25FS256S1" in names
    assert "S25FL256S1" not in names
    # bytes no keyed row carries leave only the rows whose source did not key
    # on them -- flashrom's catch-all S25FL256S......0
    assert db.parts(0x010219, "0x999999") == tuple(
        p for p in db.parts(0x010219) if not p.ext)
    # ...and bytes that are not bytes settle nothing
    assert db.parts(0x010219, "junk") == db.parts(0x010219)


@pytest.mark.parametrize(("names", "family"), [
    # one part: its own name
    (["AT25DF321A"], "AT25DF321A"),
    # the letters the id cannot settle are written as x, one per letter:
    # Linux's generic "w25q32" and flashrom's W25Q32BV..JV
    (["W25Q32", "W25Q32BV", "W25Q32FV", "W25Q32JV"], "W25Q32xx"),
    (["GD25Q32", "GD25Q32B"], "GD25Q32x"),
    # flashrom's "." is already such a letter
    (["W25Q128", "W25Q128.V"], "W25Q128xx"),
    (["MX25L25635F", "MX25L25645G"], "MX25L256x5x"),
    (["S25FL004A", "S25SL004A"], "S25xL004A"),
    # two families at one id -- a second source's part, or a rebadge -- are
    # both named rather than merged into a row of x
    (["MT25QL128", "N25Q128A13"], "MT25QL128/N25Q128A13"),
    ([], None),
])
def test_a_family_name_writes_what_the_id_cannot_settle_as_x(names, family):
    assert db.family(names) == family


@pytest.mark.parametrize(("jedec", "name", "vendor", "size"), [
    (0xC84016, "GD25Q32x", "GigaDevice", 4 << 20),
    (0x1F4701, "AT25DF321A", "Atmel", 4 << 20),
    (0x204016, "XM25QH32x", "XMC", 4 << 20),
    # an id nothing upstream lists
    (0x5A1018, None, None, None),
])
def test_a_jedec_id_looks_up_a_name_a_vendor_and_a_size(jedec, name, vendor, size):
    assert (db.name(jedec), db.vendor(jedec), db.size(jedec)) == (name, vendor, size)


def test_a_manufacturer_byte_names_whose_it_mostly_is():
    # Boya's BY25Q32 (0x684016) is in neither table, but its other parts are
    assert db.manufacturer(0x68) == "Boya/BoHong Microelectronics"
    assert db.manufacturer(0xEF) == "Winbond"
    assert db.manufacturer(0x5A) is None


def test_a_size_the_sources_disagree_on_is_no_size():
    # flashrom addresses only the first 16 MiB of an S25FL256S and says so;
    # Linux has the whole 32 MiB
    assert {p.size for p in db.parts(0x010219)} == {16 << 20, 32 << 20}
    assert db.size(0x010219) is None
