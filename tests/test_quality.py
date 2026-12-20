"""Tests for commands/quality.py — pure file-based analysis, calculators,
snapshot diffing, placement scoring, BOM audit, panelization, LTspice parsing.

Fixtures are hand-written KiCad S-expressions; no pcbnew is involved.
"""

import csv
import math
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import quality as q  # noqa: E402


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

def board_text(footprints, outline=((0, 0), (40, 0), (40, 30), (0, 30)), tracks=(), zones=0):
    parts = ['(kicad_pcb (version 20241211) (generator "test") (general (page 1))']
    if outline is not None:
        pts = " ".join(f"(xy {x} {y})" for x, y in outline)
        parts.append(f'(gr_poly (pts {pts}) (layer "Edge.Cuts") (width 0.05) (fill solid))')
    for fp in footprints:
        pads = ""
        for number, net in fp.get("pads", [("1", ""), ("2", "")]):
            pads += f' (pad "{number}" smd rect (at 0.5 0) (size 1 0.5) (layers "F.Cu" "F.Mask") (net {fp.get("net_code", 0)} "{net}"))'
        courtyard = ""
        if fp.get("courtyard"):
            xs, ys = fp["courtyard"]
            pts = f"(xy {xs} {ys}) (xy {xs + 2} {ys}) (xy {xs + 2} {ys + 2}) (xy {xs} {ys + 2})"
            courtyard = f' (fp_poly (pts {pts}) (layer "F.CrtYd") (width 0.01) (fill none))'
        parts.append(
            f' (footprint "{fp["lib_id"]}" (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000001")'
            f' (at {fp["x"]} {fp["y"]})'
            f' (property "Reference" "{fp["ref"]}" (at 0 1) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000002")'
            f'  (effects (font (size 1 1) (thickness 0.15))))'
            f' (property "Value" "{fp["value"]}" (at 0 -1) (layer "F.Fab") (uuid "00000000-0000-0000-0000-000000000003")'
            f'  (effects (font (size 1 1) (thickness 0.15)))){courtyard}{pads})'
        )
    for track in tracks:
        (x1, y1), (x2, y2), width, layer, net = track
        parts.append(
            f' (segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") (net 0 "{net}"))'
        )
    for i in range(zones):
        parts.append(f' (zone (uuid "00000000-0000-0000-0000-0000000000{i:02d}") (net 0 "GND") (layers "F.Cu"))')
    return "\n".join(parts) + "\n)"


def write_board(tmp_path, name="test.kicad_pcb", **kwargs):
    path = tmp_path / name
    path.write_text(board_text(**kwargs), encoding="utf-8")
    return path


def schematic_text(components):
    parts = ['(kicad_sch (version 20241211) (generator "test") (page 1)']
    for ref, value, footprint, lib_id in components:
        parts.append(
            f' (symbol (lib_id "{lib_id}") (at 50 50) (uuid "00000000-0000-0000-0000-000000000001")'
            f' (property "Reference" "{ref}" (at 50 50) (uuid "00000000-0000-0000-0000-000000000002"))'
            f' (property "Value" "{value}" (at 50 50) (uuid "00000000-0000-0000-0000-000000000003"))'
            f' (property "Footprint" "{footprint}" (at 50 50) (uuid "00000000-0000-0000-0000-000000000004")))'
        )
    return "\n".join(parts) + "\n)"


def good_board(tmp_path):
    return write_board(
        tmp_path,
        footprints=[
            {"ref": "U1", "value": "MCU", "lib_id": "Package_DIP:DIP-8", "x": 10, "y": 10,
             "courtyard": (9, 9), "pads": [("1", "3V3"), ("8", "GND")]},
            {"ref": "C1", "value": "100n", "lib_id": "Capacitor_SMD:C_0402_1005Metric", "x": 11, "y": 11,
             "courtyard": (10.5, 10.5), "pads": [("1", "3V3"), ("2", "GND")]},
            {"ref": "R1", "value": "10k", "lib_id": "Resistor_SMD:R_0603_1608Metric", "x": 25, "y": 20,
             "courtyard": (24, 19), "pads": [("1", "3V3"), ("2", "GND")]},
        ],
        tracks=[((10, 10), (20, 10), 0.25, "F.Cu", "3V3"), ((20, 10), (20, 20), 0.25, "F.Cu", "3V3")],
    )


# ---------------------------------------------------------------------------
# Calculators (verified against published reference points)
# ---------------------------------------------------------------------------

def test_trace_width_matches_ipc2221_reference_points():
    assert q.calculate_trace_width(2.0, 1.0, 20, "external")["min_width_mm"] == pytest.approx(0.51, abs=0.01)
    assert q.calculate_trace_width(1.0, 1.0, 10, "internal")["min_width_mm"] == pytest.approx(0.78, abs=0.01)
    assert q.calculate_trace_width(5.0, 1.0, 20, "external")["min_width_mm"] == pytest.approx(1.82, abs=0.02)


def test_trace_width_rejects_bad_inputs():
    assert q.calculate_trace_width(0, 1.0)["success"] is False
    assert q.calculate_trace_width(1.0, 3.0)["success"] is False


def test_microstrip_impedance_reference_points():
    # aestechno Hammerstad-Jensen table, er 4.3, 1 oz copper.
    for height, width in [(0.1, 0.170), (0.2, 0.360), (0.36, 0.667), (1.6, 3.07)]:
        assert q.estimate_impedance("microstrip", height, 4.3, width)["z0_ohm"] == pytest.approx(50, abs=1.0)


def test_stripline_impedance_reference_points():
    # electronicscalc / aestechno, er 4.3, 1 oz: 50 ohm widths by plane spacing.
    for spacing, width in [(0.4, 0.125), (0.8, 0.294), (1.0, 0.378)]:
        assert q.estimate_impedance("stripline", spacing, 4.3, width)["z0_ohm"] == pytest.approx(50, abs=1.5)


def test_impedance_rejects_bad_inputs():
    assert q.estimate_impedance("coplanar", 0.2, 4.2, 0.4)["success"] is False
    assert q.estimate_impedance("microstrip", 0, 4.2, 0.4)["success"] is False


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def test_board_outline_poly_and_missing(tmp_path):
    board = q.parse_sexp(good_board(tmp_path))
    outline = q.board_outline(board)
    assert outline["found"] is True and outline["kind"] == "gr_poly"
    assert outline["bbox"] == [0, 0, 40, 30]

    bare = q.parse_sexp(write_board(tmp_path, "bare.kicad_pcb", footprints=[], outline=None))
    assert q.board_outline(bare)["found"] is False


def test_board_outline_line_chain(tmp_path):
    """KiCad 10 writes rounded-rectangle outlines as gr_line/gr_arc chains."""
    path = tmp_path / "chain.kicad_pcb"
    path.write_text(
        '(kicad_pcb (version 20241211)\n'
        ' (gr_line (start 3 0) (end 82 0) (layer "Edge.Cuts"))\n'
        ' (gr_arc (start 82 0) (mid 84.12 0.88) (end 85 3) (layer "Edge.Cuts"))\n'
        ' (gr_line (start 85 3) (end 85 52) (layer "Edge.Cuts"))\n'
        ' (gr_line (start 85 52) (end 3 52) (layer "Edge.Cuts"))\n'
        ' (gr_line (start 3 52) (end 3 0) (layer "Edge.Cuts")))\n',
        encoding="utf-8",
    )
    outline = q.board_outline(q.parse_sexp(path))
    assert outline["found"] is True and outline["kind"] == "gr_line_chain"
    assert outline["bbox"] == [3, 0, 85, 52] and outline["closed"] is True


def test_board_footprints_extracts_pads_and_courtyard(tmp_path):
    fps = q.board_footprints(q.parse_sexp(good_board(tmp_path)))
    by_ref = {f["reference"]: f for f in fps}
    assert by_ref["U1"]["pads"][0] == {"number": "1", "net": "3V3", "type": "smd"}
    assert by_ref["U1"]["courtyard"] == [9, 9, 11, 11]
    assert by_ref["C1"]["at"] == [11, 11]


# ---------------------------------------------------------------------------
# Placement scoring
# ---------------------------------------------------------------------------

def test_score_placement_good_board_scores_high(tmp_path):
    result = q.score_placement(good_board(tmp_path))
    assert result["success"] is True
    assert result["score"] >= 90
    assert result["verdict"] == "pass"
    assert not any(d["kind"] == "outside_outline" for d in result["deductions"])


def test_score_placement_flags_outside_overlap_and_far_decoupling(tmp_path):
    path = write_board(
        tmp_path,
        footprints=[
            {"ref": "U1", "value": "MCU", "lib_id": "Package_DIP:DIP-8", "x": 10, "y": 10,
             "courtyard": (9, 9), "pads": [("1", "3V3"), ("8", "GND")]},
            # Courtyard overlaps U1 and sits far from any 3V3 footprint.
            {"ref": "C1", "value": "100n", "lib_id": "Capacitor_SMD:C_0402_1005Metric", "x": 10, "y": 10,
             "courtyard": (9.5, 9.5), "pads": [("1", "3V3"), ("2", "GND")]},
            {"ref": "C2", "value": "100n", "lib_id": "Capacitor_SMD:C_0402_1005Metric", "x": 38, "y": 28,
             "courtyard": (37, 27), "pads": [("1", "3V3"), ("2", "GND")]},
            # Outside the outline.
            {"ref": "R9", "value": "10k", "lib_id": "Resistor_SMD:R_0603_1608Metric", "x": 45, "y": 20,
             "courtyard": (44, 19), "pads": [("1", "GND"), ("2", "GND")]},
        ],
    )
    result = q.score_placement(path)
    kinds = {d["kind"] for d in result["deductions"]}
    assert "outside_outline" in kinds
    assert "courtyard_overlap" in kinds
    assert "decoupling_distance" in kinds
    assert result["score"] == 82  # 100 - 8 (outside) - 6 (courtyard) - 4 (decoupling)


# ---------------------------------------------------------------------------
# Snapshot diff
# ---------------------------------------------------------------------------

def test_diff_snapshots_files_and_board(tmp_path):
    a = tmp_path / "a"; b = tmp_path / "b"
    a.mkdir(); b.mkdir()
    (a / "notes.txt").write_text("same")
    (b / "notes.txt").write_text("same")
    (a / "old.txt").write_text("gone")
    (b / "new.txt").write_text("fresh")
    (a / "test.kicad_pcb").write_text(board_text([{"ref": "R1", "value": "10k",
                                                   "lib_id": "Resistor_SMD:R_0603_1608Metric", "x": 5, "y": 5}]))
    (b / "test.kicad_pcb").write_text(board_text([
        {"ref": "R1", "value": "10k", "lib_id": "Resistor_SMD:R_0603_1608Metric", "x": 5, "y": 5},
        {"ref": "C1", "value": "100n", "lib_id": "Capacitor_SMD:C_0402_1005Metric", "x": 8, "y": 5},
    ]))
    result = q.diff_snapshot_dirs(a, b)
    assert result["success"] is True
    assert result["added_files"] == ["new.txt"]
    assert result["removed_files"] == ["old.txt"]
    assert "C1" in result["board"]["added"]


# ---------------------------------------------------------------------------
# Sync audit / skew
# ---------------------------------------------------------------------------

def test_audit_sync_reports_all_mismatch_kinds(tmp_path):
    sch = tmp_path / "test.kicad_sch"
    sch.write_text(schematic_text([
        ("R1", "10k", "Resistor_SMD:R_0603_1608Metric", "Device:R"),
        ("R2", "1k", "Resistor_SMD:R_0603_1608Metric", "Device:R"),
    ]))
    board = write_board(tmp_path, footprints=[
        {"ref": "R1", "value": "10k", "lib_id": "Resistor_SMD:R_0805_2012Metric", "x": 5, "y": 5},
        {"ref": "R3", "value": "4k7", "lib_id": "Resistor_SMD:R_0603_1608Metric", "x": 9, "y": 5},
    ])
    result = q.audit_sync(sch, board)
    assert result["only_in_schematic"] == ["R2"]
    assert result["only_on_board"] == ["R3"]
    assert result["footprint_mismatches"][0]["reference"] == "R1"


def test_measure_pair_skew_explicit_and_scan(tmp_path):
    path = write_board(tmp_path, footprints=[], tracks=[
        ((0, 0), (10, 0), 0.2, "F.Cu", "CLK_P"),
        ((0, 1), (6, 1), 0.2, "F.Cu", "CLK_N"),
        ((0, 2), (3, 2), 0.2, "F.Cu", "DATA"),
    ])
    explicit = q.measure_pair_skew(path, "CLK_P", "CLK_N")
    assert explicit["length_a_mm"] == pytest.approx(10) and explicit["skew_mm"] == pytest.approx(4)
    scanned = q.measure_pair_skew(path)
    assert [p["net_a"] for p in scanned["pairs"]] == ["CLK_P"]


# ---------------------------------------------------------------------------
# Patterns / BOM
# ---------------------------------------------------------------------------

def test_patterns_round_trip():
    names = {p["name"] for p in q.list_patterns()["patterns"]}
    assert {"decoupling", "i2c_bus", "crystal", "ldo_power"} <= names
    plan = q.get_pattern("decoupling")
    assert plan["success"] is True and plan["components"]
    assert any("pin2 -> GND" in c for c in plan["connections"])
    assert q.get_pattern("nope")["success"] is False


def test_audit_bom_rows_with_lookup(tmp_path):
    bom = tmp_path / "bom.csv"
    with bom.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["Designator", "Value", "Footprint", "LCSC", "Quantity"])
        writer.writeheader()
        writer.writerow({"Designator": "R1", "Value": "10k", "Footprint": "R_0603", "LCSC": "C100", "Quantity": "1"})
        writer.writerow({"Designator": "R1", "Value": "10k", "Footprint": "", "LCSC": "", "Quantity": "1"})
        writer.writerow({"Designator": "U1", "Value": "MCU", "Footprint": "DIP-8", "LCSC": "C200", "Quantity": "1"})
        writer.writerow({"Designator": "C1", "Value": "100n", "Footprint": "C_0402", "LCSC": "C999", "Quantity": "1"})

    def lookup(lcsc):
        return {"C100": {"stock": 500, "library_type": "Basic", "price_breaks": [{"price": 0.01}]},
                "C200": {"stock": 0, "library_type": "Extended", "price_breaks": [{"price": 2.50}]}}[lcsc] if lcsc in ("C100", "C200") else None

    result = q.audit_bom_rows(q.parse_bom_csv(bom)["rows"], lookup=lookup, quantity=10)
    kinds = {i["kind"] for i in result["issues"]}
    assert "missing_lcsc" in kinds and "missing_footprint" in kinds
    assert "out_of_stock" in kinds and "extended_part" in kinds and "lcsc_not_found" in kinds
    assert any(i["kind"] == "duplicate_designators" for i in result["issues"])
    assert result["estimated_component_cost_usd"] == pytest.approx((0.01 + 2.50) * 10)


# ---------------------------------------------------------------------------
# Panelization
# ---------------------------------------------------------------------------

def test_plan_panel_dimensions(tmp_path):
    plan = q.plan_panel(good_board(tmp_path), 2, 2, rail_width_mm=5.0, spacing_mm=3.0)
    assert plan["success"] is True
    assert plan["panel_mm"] == [93.0, 73.0]
    assert plan["copies"] == 4


def test_generate_panel_pcb_duplicates_footprints(tmp_path):
    out = tmp_path / "panel.kicad_pcb"
    result = q.generate_panel_pcb(good_board(tmp_path), out, 2, 1, rail_width_mm=5.0, spacing_mm=3.0)
    assert result["success"] is True
    fps = q.board_footprints(q.parse_sexp(out))
    assert len(fps) == 6  # 3 source footprints x 2 copies
    xs = sorted({f["at"][0] for f in fps if f["reference"] == "R1"})
    assert len(xs) == 2 and xs[1] - xs[0] == pytest.approx(43)  # 40 mm board + 3 mm spacing


# ---------------------------------------------------------------------------
# LTspice parsing
# ---------------------------------------------------------------------------

def test_parse_ltspice_raw_synthetic(tmp_path):
    raw = tmp_path / "sim.raw"
    header = b"Title: test circuit\nVariables=2\n0\ttime\n1\tV(out)\nBinary:\n"
    body = b"".join(struct.pack("<dd", float(i), i * 1.5) for i in range(4))
    raw.write_bytes(header + body)
    result = q.parse_ltspice_raw(raw)
    assert result["success"] is True
    assert result["variables"] == ["time", "V(out)"] and result["samples"] == 4
    assert result["summary"]["V(out)"] == {"first": 0.0, "last": 4.5, "min": 0.0, "max": 4.5, "samples": 4}


def test_parse_ltspice_raw_rejects_text(tmp_path):
    path = tmp_path / "x.raw"; path.write_text("not a binary raw file")
    assert q.parse_ltspice_raw(path)["success"] is False


def test_parse_ltspice_log_measurements(tmp_path):
    log = tmp_path / "sim.log"
    log.write_text("Circuit: test\nDate: today\n.meas i1 peak\n i1: 3.3 V\nError: none\n")
    result = q.parse_ltspice_log(log)
    assert result["measurements"] == {"i1": "3.3 V"} and result["has_measurement"] is True
