"""delete_schematic_component leaves nothing behind; clean_schematic clears old leftovers.

Deleted parts used to leave their no-connect marks in empty space, which ERC reports
as no_connect_dangling on a sheet nobody is looking at.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from commands.schematic_cleanup import clean_schematic, delete_symbols  # noqa: E402
from sheet_builder import ROOT, SheetBuilder, groups, needs_kicad, netlist, project  # noqa: E402

pytestmark = pytest.mark.unit
CHILD = "bbbb0000-0000-0000-0000-000000000002"
BLOCK = "cccc0000-0000-0000-0000-000000000003"


def delete(path, *refs, **more):
    return delete_symbols({"schematicPath": str(path), "references": list(refs), **more})


def clean(path, **more):
    return clean_schematic({"schematicPath": str(path), **more})


def pair():
    """R1 and R2 side by side, their upper pins joined; R1.2 and R2.2 marked open."""
    s = SheetBuilder()
    s.part("R1", "R", 50.8, 50.8).part("R2", "R", 63.5, 50.8)
    s.wire(50.8, 46.99, 50.8, 40.64, 63.5, 40.64, 63.5, 46.99)
    return s.no_connect(50.8, 54.61).no_connect(63.5, 54.61)


class TestDelete:
    def test_the_mark_at_a_deleted_pin_goes_and_the_others_stay(self, tmp_path):
        path = project(tmp_path, pair())
        r = delete(path, "R1")
        assert r["success"], r
        assert r["removedNoConnects"] == [{"x": 50.8, "y": 54.61}]
        text = path.read_text()
        assert "(no_connect (at 63.5 54.61)" in text and "(no_connect (at 50.8 54.61)" not in text
        assert "1 no-connect mark at (50.8, 54.61)" in r["message"]

    def test_a_mark_stays_when_another_pin_is_there(self, tmp_path):
        s = pair().part("R3", "R", 50.8, 58.42)  # R3.1 touches R1.2
        path = project(tmp_path, s)
        assert delete(path, "R1")["removedNoConnects"] == []
        assert "(no_connect (at 50.8 54.61)" in path.read_text()

    def test_open_wires_are_reported_and_kept(self, tmp_path):
        path = project(tmp_path, pair())
        r = delete(path, "R1")
        assert r["endingInNothing"] == ["wire end (50.8, 46.99), leads to R2.1"]
        assert "cleanup: true" in r["message"]
        assert path.read_text().count("(wire ") == 3

    def test_cleanup_takes_the_wire_back_to_the_next_connection(self, tmp_path):
        s = pair().part("R3", "R", 57.15, 50.8).wire(57.15, 46.99, 57.15, 40.64)
        path = project(tmp_path, s.junction(57.15, 40.64))
        r = delete(path, "R1", cleanup=True)
        assert r["success"], r
        text = path.read_text()
        assert "(xy 50.8" not in text and "(junction" not in text
        assert "(xy 57.15 40.64) (xy 63.5 40.64)" in text
        assert "1 symbol" in r["message"]

    def test_cleanup_takes_a_power_symbol_and_label_left_alone(self, tmp_path):
        s = SheetBuilder().part("R1", "R", 50.8, 50.8).wire(50.8, 54.61, 50.8, 60.96)
        s.power("GND", 50.8, 60.96).label("EN", 50.8, 46.99)
        path = project(tmp_path, s)
        kept = delete(project(tmp_path, s), "R1")
        assert any("GND" in line for line in kept["endingInNothing"])
        assert any('label "EN"' in line for line in kept["endingInNothing"])
        path = project(tmp_path, s)
        assert delete(path, "R1", cleanup=True)["success"]
        text = path.read_text()
        assert (
            "(wire" not in text and "#PWR" not in text.split("(sheet_inst")[0].split(")\n\t)\n")[-1]
        )
        assert '(label "EN"' not in text

    def test_ground_with_its_flag_is_not_a_leftover(self, tmp_path):
        s = SheetBuilder().part("R1", "R", 50.8, 50.8).wire(50.8, 54.61, 50.8, 60.96)
        s.power("GND", 50.8, 60.96).power("PWR_FLAG", 50.8, 60.96)
        path = project(tmp_path, s)
        assert delete(path, "R1", cleanup=True)["success"]
        assert '"PWR_FLAG"' in path.read_text() and "(wire" in path.read_text()

    def test_several_parts_or_none(self, tmp_path):
        path = project(tmp_path, pair())
        before = path.read_bytes()
        r = delete(path, "R1", "R9")
        assert not r["success"] and "'R9'" in r["message"] and "R1, R2" in r["message"]
        assert path.read_bytes() == before
        assert delete(path, "R1", "R2", cleanup=True)["deleted_count"] == 2
        assert "(wire" not in path.read_text() and "(no_connect" not in path.read_text()

    def test_one_unit_keeps_the_marks_of_the_other(self, tmp_path):
        s = SheetBuilder().part("U1", "OP", 50.8, 50.8).part("U1", "OP", 50.8, 76.2, unit=2)
        path = project(tmp_path, s.no_connect(43.18, 50.8).no_connect(43.18, 76.2))
        r = delete_symbols({"schematicPath": str(path), "reference": "U1", "unit": 1})
        assert r["removedNoConnects"] == [{"x": 43.18, "y": 50.8}]
        assert "(at 43.18 76.2)" in path.read_text()

    def test_mirrored_and_turned_part(self, tmp_path):
        # Turned by 90 and mirrored: U1.1 (A) ends at (53.34, 58.42).
        s = SheetBuilder().part("U1", "U", 50.8, 50.8, angle=90, mirror="y")
        path = project(tmp_path, s.no_connect(53.34, 58.42).no_connect(48.26, 58.42))
        assert len(delete(path, "U1")["removedNoConnects"]) == 2

    def test_a_label_with_a_pin_above_is_left_for_sync(self, tmp_path):
        root = SheetBuilder().block(
            "Power",
            "power.kicad_sch",
            50.8,
            50.8,
            25.4,
            12.7,
            [("EN", "input", 50.8, 53.34, 180)],
            BLOCK,
        )
        project(tmp_path, root)
        child = SheetBuilder(CHILD, f"/{ROOT}/{BLOCK}").part("R1", "R", 50.8, 50.8)
        path = child.hier("EN", 50.8, 46.99, 90).write(tmp_path / "power.kicad_sch")
        r = delete(path, "R1", cleanup=True)
        assert 'parent sheet block still has a pin "EN"' in r["message"]
        assert '(hierarchical_label "EN"' in path.read_text()

    def test_the_rest_of_the_file_keeps_every_byte(self, tmp_path):
        s = pair().text("note", 10.16, 10.16)
        path = project(tmp_path, s)
        before = path.read_text().splitlines()
        delete(path, "R1")
        after = path.read_text().splitlines()
        assert [line for line in after if line not in before] == []


def littered():
    s = pair()
    s.no_connect(101.6, 50.8)  # on nothing
    s.no_connect(63.5, 54.61)  # twice
    s.wire(101.6, 60.96, 111.76, 60.96)  # joins nothing
    s.wire(120.65, 50.8, 120.65, 50.8)  # zero length
    s.wire(63.5, 40.64, 50.8, 40.64)  # drawn twice, the other way round
    s.label("LOST", 101.6, 71.12)
    s.power("GND", 101.6, 81.28)
    s.junction(127, 127)
    return s


class TestClean:
    def test_removes_each_kind_of_leftover_and_nothing_else(self, tmp_path):
        clean_path = project(tmp_path, pair(), "tidy")
        path = project(tmp_path, littered())
        r = clean(path, scope="sheet")
        assert r["success"], r
        assert len(r["removed"]) == 8
        text = path.read_text()
        for gone in ("LOST", "(at 101.6", "(xy 101.6", "(xy 120.65", "(junction"):
            assert gone not in text.split("(lib_symbols")[1], gone
        assert text.count("(wire") == clean_path.read_text().count("(wire")
        assert clean(path)["message"].startswith("Nothing to clean")

    def test_dry_run_writes_nothing(self, tmp_path):
        path = project(tmp_path, littered())
        before = path.read_bytes()
        r = clean(path, dryRun=True)
        assert r["message"].startswith("Would remove 8") and path.read_bytes() == before

    def test_whole_project_from_any_sheet_or_one_sheet(self, tmp_path):
        root = SheetBuilder().no_connect(127, 127)
        root.block("Power", "power.kicad_sch", 50.8, 50.8, 25.4, 12.7, uuid=BLOCK)
        root_path = project(tmp_path, root)
        child = SheetBuilder(CHILD, f"/{ROOT}/{BLOCK}").part("R1", "R", 50.8, 50.8)
        path = child.write(tmp_path / "power.kicad_sch")
        assert clean(path, scope="sheet")["removed"] == []
        r = clean(path)
        assert "/ (demo.kicad_sch): no-connect mark (127, 127): on no pin" in r["message"]
        assert "(no_connect" not in root_path.read_text()

    def test_names_joined_by_a_wire_are_no_leftover(self, tmp_path):
        s = pair().wire(101.6, 60.96, 111.76, 60.96)
        s.label("A", 101.6, 60.96).label("B", 111.76, 60.96)
        assert clean(project(tmp_path, s))["removed"] == []

    def test_a_sheet_with_an_unknown_symbol_keeps_its_marks(self, tmp_path):
        path = project(tmp_path, pair())
        path.write_text(path.read_text().replace('(symbol "Demo:R"', '(symbol "Demo:Gone"'))
        r = clean(path)
        assert r["removed"] == [] and "pins unknown" in r["message"]

    def test_a_changed_netlist_stops_it(self, tmp_path, monkeypatch):
        from commands import schematic_cleanup
        from utils.netlist_proof import Proof

        monkeypatch.setattr(
            schematic_cleanup,
            "prove",
            lambda *a, **k: Proof(False, differences=["net X falls apart"]),
        )
        path = project(tmp_path, littered())
        before = path.read_bytes()
        r = clean(path)
        assert not r["success"] and "net X falls apart" in r["message"]
        assert path.read_bytes() == before

    def test_without_kicad_it_says_not_verified(self, tmp_path, monkeypatch):
        monkeypatch.setattr("utils.netlist_proof.resolve_kicad_cli", lambda: None)
        assert (
            "not verified: kicad-cli was not found"
            in clean(project(tmp_path, littered()))["message"]
        )

    @needs_kicad
    def test_kicad_agrees(self, tmp_path):
        path = project(tmp_path, littered())
        before = netlist(path).pad_nets
        assert "netlist is unchanged" in clean(path)["message"]
        assert netlist(path).pad_nets == before
        assert groups(path) == [["R1.1", "R2.1"]]
