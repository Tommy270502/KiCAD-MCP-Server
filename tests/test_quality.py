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
            # Given in board mm; KiCad stores it relative to the footprint.
            xs, ys = fp["courtyard"][0] - fp["x"], fp["courtyard"][1] - fp["y"]
            pts = f"(xy {xs} {ys}) (xy {xs + 2} {ys}) (xy {xs + 2} {ys + 2}) (xy {xs} {ys + 2})"
            courtyard = f' (fp_poly (pts {pts}) (layer "F.CrtYd") (width 0.01) (fill none))'
        parts.append(
            f' (footprint "{fp["lib_id"]}" (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000001")'
            f' (at {fp["x"]} {fp["y"]})'
            f' (property "Reference" "{fp["ref"]}" (at 0 1) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000002")'
            f"  (effects (font (size 1 1) (thickness 0.15))))"
            f' (property "Value" "{fp["value"]}" (at 0 -1) (layer "F.Fab") (uuid "00000000-0000-0000-0000-000000000003")'
            f"  (effects (font (size 1 1) (thickness 0.15)))){courtyard}{pads})"
        )
    for track in tracks:
        (x1, y1), (x2, y2), width, layer, net = track
        parts.append(
            f' (segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "{layer}") (net 0 "{net}"))'
        )
    for i in range(zones):
        parts.append(
            f' (zone (uuid "00000000-0000-0000-0000-0000000000{i:02d}") (net 0 "GND") (layers "F.Cu"))'
        )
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
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_DIP:DIP-8",
                "x": 10,
                "y": 10,
                "courtyard": (9, 9),
                "pads": [("1", "3V3"), ("8", "GND")],
            },
            {
                "ref": "C1",
                "value": "100n",
                "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                "x": 11,
                "y": 11,
                "courtyard": (10.5, 10.5),
                "pads": [("1", "3V3"), ("2", "GND")],
            },
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 25,
                "y": 20,
                "courtyard": (24, 19),
                "pads": [("1", "3V3"), ("2", "GND")],
            },
        ],
        tracks=[
            ((10, 10), (20, 10), 0.25, "F.Cu", "3V3"),
            ((20, 10), (20, 20), 0.25, "F.Cu", "3V3"),
        ],
    )


# ---------------------------------------------------------------------------
# Calculators (verified against published reference points)
# ---------------------------------------------------------------------------


def test_trace_width_matches_ipc2221_reference_points():
    assert q.calculate_trace_width(2.0, 1.0, 20, "external")["min_width_mm"] == pytest.approx(
        0.51, abs=0.01
    )
    assert q.calculate_trace_width(1.0, 1.0, 10, "internal")["min_width_mm"] == pytest.approx(
        0.78, abs=0.01
    )
    assert q.calculate_trace_width(5.0, 1.0, 20, "external")["min_width_mm"] == pytest.approx(
        1.82, abs=0.02
    )


def test_trace_width_rejects_bad_inputs():
    assert q.calculate_trace_width(0, 1.0)["success"] is False
    assert q.calculate_trace_width(1.0, 3.0)["success"] is False


def test_microstrip_impedance_reference_points():
    # aestechno Hammerstad-Jensen table, er 4.3, 1 oz copper.
    for height, width in [(0.1, 0.170), (0.2, 0.360), (0.36, 0.667), (1.6, 3.07)]:
        assert q.estimate_impedance("microstrip", height, 4.3, width)["z0_ohm"] == pytest.approx(
            50, abs=1.0
        )


def test_stripline_impedance_reference_points():
    # electronicscalc / aestechno, er 4.3, 1 oz: 50 ohm widths by plane spacing.
    for spacing, width in [(0.4, 0.125), (0.8, 0.294), (1.0, 0.378)]:
        assert q.estimate_impedance("stripline", spacing, 4.3, width)["z0_ohm"] == pytest.approx(
            50, abs=1.5
        )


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
        "(kicad_pcb (version 20241211)\n"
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
    assert by_ref["U1"]["pads"][0] == {
        "number": "1",
        "net": "3V3",
        "type": "smd",
        "at": [0.5, 0],
        "angle": 0.0,
        "size": [1, 0.5],
        "layers": ["F.Cu", "F.Mask"],
    }
    assert sorted(by_ref["U1"]["courtyards"]["F"]) == [[9, 9], [9, 11], [11, 9], [11, 11]]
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
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_DIP:DIP-8",
                "x": 10,
                "y": 10,
                "courtyard": (9, 9),
                "pads": [("1", "3V3"), ("8", "GND")],
            },
            # Courtyard overlaps U1 and sits far from any 3V3 footprint.
            {
                "ref": "C1",
                "value": "100n",
                "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                "x": 10,
                "y": 10,
                "courtyard": (9.5, 9.5),
                "pads": [("1", "3V3"), ("2", "GND")],
            },
            {
                "ref": "C2",
                "value": "100n",
                "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                "x": 38,
                "y": 28,
                "courtyard": (37, 27),
                "pads": [("1", "3V3"), ("2", "GND")],
            },
            # Outside the outline.
            {
                "ref": "R9",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 45,
                "y": 20,
                "courtyard": (44, 19),
                "pads": [("1", "GND"), ("2", "GND")],
            },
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
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "notes.txt").write_text("same")
    (b / "notes.txt").write_text("same")
    (a / "old.txt").write_text("gone")
    (b / "new.txt").write_text("fresh")
    (a / "test.kicad_pcb").write_text(
        board_text(
            [
                {
                    "ref": "R1",
                    "value": "10k",
                    "lib_id": "Resistor_SMD:R_0603_1608Metric",
                    "x": 5,
                    "y": 5,
                }
            ]
        )
    )
    (b / "test.kicad_pcb").write_text(
        board_text(
            [
                {
                    "ref": "R1",
                    "value": "10k",
                    "lib_id": "Resistor_SMD:R_0603_1608Metric",
                    "x": 5,
                    "y": 5,
                },
                {
                    "ref": "C1",
                    "value": "100n",
                    "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                    "x": 8,
                    "y": 5,
                },
            ]
        )
    )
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
    sch.write_text(
        schematic_text(
            [
                ("R1", "10k", "Resistor_SMD:R_0603_1608Metric", "Device:R"),
                ("R2", "1k", "Resistor_SMD:R_0603_1608Metric", "Device:R"),
            ]
        )
    )
    board = write_board(
        tmp_path,
        footprints=[
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0805_2012Metric",
                "x": 5,
                "y": 5,
            },
            {
                "ref": "R3",
                "value": "4k7",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 9,
                "y": 5,
            },
        ],
    )
    result = q.audit_sync(sch, board)
    assert result["only_in_schematic"] == ["R2"]
    assert result["only_on_board"] == ["R3"]
    assert result["footprint_mismatches"][0]["reference"] == "R1"


def test_measure_pair_skew_explicit_and_scan(tmp_path):
    path = write_board(
        tmp_path,
        footprints=[],
        tracks=[
            ((0, 0), (10, 0), 0.2, "F.Cu", "CLK_P"),
            ((0, 1), (6, 1), 0.2, "F.Cu", "CLK_N"),
            ((0, 2), (3, 2), 0.2, "F.Cu", "DATA"),
        ],
    )
    explicit = q.measure_pair_skew(path, "CLK_P", "CLK_N")
    assert explicit["length_a_mm"] == pytest.approx(10) and explicit["skew_mm"] == pytest.approx(4)
    scanned = q.measure_pair_skew(path)
    assert [p["net_a"] for p in scanned["pairs"]] == ["CLK_P"]


# ---------------------------------------------------------------------------
# Patterns / BOM
# ---------------------------------------------------------------------------


def test_patterns_round_trip():
    names = {p["name"] for p in q.list_patterns()["patterns"]}
    assert {
        "decoupling",
        "i2c_bus",
        "crystal",
        "ldo_power",
        "reset_pullup",
        "led_series",
        "gpio_pullup",
    } <= names
    plan = q.get_pattern("decoupling")
    assert plan["success"] is True and plan["components"]
    assert any("pin2 -> GND" in c for c in plan["connections"])
    assert q.get_pattern("nope")["success"] is False


def test_audit_bom_rows_with_lookup(tmp_path):
    bom = tmp_path / "bom.csv"
    with bom.open("w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["Designator", "Value", "Footprint", "LCSC", "Quantity"]
        )
        writer.writeheader()
        writer.writerow(
            {
                "Designator": "R1",
                "Value": "10k",
                "Footprint": "R_0603",
                "LCSC": "C100",
                "Quantity": "1",
            }
        )
        writer.writerow(
            {"Designator": "R1", "Value": "10k", "Footprint": "", "LCSC": "", "Quantity": "1"}
        )
        writer.writerow(
            {
                "Designator": "U1",
                "Value": "MCU",
                "Footprint": "DIP-8",
                "LCSC": "C200",
                "Quantity": "1",
            }
        )
        writer.writerow(
            {
                "Designator": "C1",
                "Value": "100n",
                "Footprint": "C_0402",
                "LCSC": "C999",
                "Quantity": "1",
            }
        )

    def lookup(lcsc):
        return (
            {
                "C100": {"stock": 500, "library_type": "Basic", "price_breaks": [{"price": 0.01}]},
                "C200": {"stock": 0, "library_type": "Extended", "price_breaks": [{"price": 2.50}]},
            }[lcsc]
            if lcsc in ("C100", "C200")
            else None
        )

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
    result = q.generate_panel_pcb(
        good_board(tmp_path), out, 2, 1, rail_width_mm=5.0, spacing_mm=3.0
    )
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
    assert result["summary"]["V(out)"] == {
        "first": 0.0,
        "last": 4.5,
        "min": 0.0,
        "max": 4.5,
        "samples": 4,
    }


def test_parse_ltspice_raw_rejects_text(tmp_path):
    path = tmp_path / "x.raw"
    path.write_text("not a binary raw file")
    assert q.parse_ltspice_raw(path)["success"] is False


def test_parse_ltspice_log_measurements(tmp_path):
    log = tmp_path / "sim.log"
    log.write_text("Circuit: test\nDate: today\n.meas i1 peak\n i1: 3.3 V\nError: none\n")
    result = q.parse_ltspice_log(log)
    assert result["measurements"] == {"i1": "3.3 V"} and result["has_measurement"] is True


# ---------------------------------------------------------------------------
# ERC / DRC diagnosis
# ---------------------------------------------------------------------------


def test_explain_erc_report_maps_known_types_and_counts():
    report = {
        "source": "test.kicad_sch",
        "violations": [],
        "sheets": [
            {
                "path": "/",
                "violations": [
                    {
                        "type": "power_pin_not_driven",
                        "severity": "error",
                        "description": "Power pin not driven",
                        "items": [{"description": "U1 pin 1", "pos": {"x": 1, "y": 2}}],
                    },
                    {
                        "type": "pin_not_connected",
                        "severity": "warning",
                        "description": "Pin not connected",
                        "items": [],
                    },
                    {
                        "type": "some_future_check",
                        "severity": "info",
                        "description": "Mystery",
                        "items": [],
                    },
                ],
            }
        ],
    }
    result = q.explain_erc_report(report)
    assert result["counts"] == {"error": 1, "warning": 1, "info": 1}
    assert "power pin" in result["issues"][0]["cause"].lower()
    assert result["issues"][0]["locations"][0]["description"] == "U1 pin 1"
    assert result["coverage"]["unmapped_types"] == ["some_future_check"]


def test_explain_drc_report_maps_silkscreen_and_unconnected():
    report = {
        "source": "test.kicad_pcb",
        "violations": [
            {
                "type": "silk_overlap",
                "severity": "warning",
                "description": "Silkscreen clearance",
                "items": [{"description": "Circle of TP6", "pos": {"x": 5.5, "y": 16.5}}],
            },
            {
                "type": "unconnected_items",
                "severity": "error",
                "description": "Unconnected",
                "items": [],
            },
        ],
        "unconnected_items": [{"description": "Net DATA", "pos": {"x": 0, "y": 0}}],
    }
    result = q.explain_drc_report(report)
    assert result["counts"]["warning"] == 1 and result["counts"]["error"] == 1
    assert "Silkscreen" in result["issues"][0]["cause"]
    assert len(result["unconnected_items"]) == 1


# ---------------------------------------------------------------------------
# Board audits
# ---------------------------------------------------------------------------


def test_audit_decoupling_good_and_missing(tmp_path):
    good = write_board(
        tmp_path,
        "good.kicad_pcb",
        footprints=[
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_DIP:DIP-8",
                "x": 10,
                "y": 10,
                "pads": [("1", "3V3"), ("8", "GND")],
            },
            {
                "ref": "C1",
                "value": "100n",
                "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                "x": 11,
                "y": 11,
                "pads": [("1", "3V3"), ("2", "GND")],
            },
        ],
    )
    assert q.audit_decoupling(good)["verdict"] == "ok"
    bare = write_board(
        tmp_path,
        footprints=[
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_DIP:DIP-8",
                "x": 10,
                "y": 10,
                "pads": [("1", "3V3"), ("8", "GND")],
            },
        ],
    )
    result = q.audit_decoupling(bare)
    assert result["verdict"] == "issues"
    assert result["issues"][0] == {
        "kind": "missing_decoupling",
        "reference": "U1",
        "net": "3V3",
        "detail": "No capacitor on 3V3+GND near U1.",
    }


def test_audit_decoupling_too_far(tmp_path):
    path = write_board(
        tmp_path,
        footprints=[
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_DIP:DIP-8",
                "x": 5,
                "y": 5,
                "pads": [("1", "3V3"), ("8", "GND")],
            },
            {
                "ref": "C1",
                "value": "100n",
                "lib_id": "Capacitor_SMD:C_0402_1005Metric",
                "x": 20,
                "y": 20,
                "pads": [("1", "3V3"), ("2", "GND")],
            },
        ],
    )
    result = q.audit_decoupling(path)
    assert result["issues"][0]["kind"] == "decoupling_too_far"
    assert result["issues"][0]["distance_mm"] == pytest.approx(math.hypot(15, 15), abs=0.01)


def test_audit_testpoints_flags_missing_coverage(tmp_path):
    result = q.audit_testpoints(good_board(tmp_path))
    kinds = {i["kind"] for i in result["issues"]}
    assert "no_testpoints" in kinds and "power_net_without_testpoint" in kinds
    assert result["testpoint_count"] == 0


def test_audit_silkscreen_detects_text_on_pad(tmp_path):
    # Reference text sits at the footprint origin, inside pad 1's bbox.
    path = tmp_path / "silk.kicad_pcb"
    path.write_text(
        "(kicad_pcb (version 20241211)\n"
        ' (footprint "Resistor_SMD:R_0603_1608Metric" (layer "F.Cu") (at 10 10)\n'
        '  (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
        '  (pad "1" smd rect (at 0 0) (size 1 0.5) (layers "F.Cu") (net 0 "A"))\n'
        '  (pad "2" smd rect (at 2 0) (size 1 0.5) (layers "F.Cu") (net 0 "B"))))\n',
        encoding="utf-8",
    )
    result = q.audit_silkscreen(path)
    assert result["verdict"] == "issues"
    assert result["issues"][0]["pad"] == "1"
    assert q.audit_silkscreen(path, clearance_mm=0.0)["issues"]  # still on pad


def test_summarize_copper_by_class_groups_nets(tmp_path):
    path = write_board(
        tmp_path,
        footprints=[],
        tracks=[
            ((0, 0), (10, 0), 0.25, "F.Cu", "3V3"),
            ((0, 1), (10, 1), 0.25, "F.Cu", "GND"),
            ((0, 2), (4, 2), 0.2, "F.Cu", "CLK_P"),
            ((0, 3), (4, 3), 0.2, "F.Cu", "CLK_N"),
            ((0, 4), (2, 4), 0.2, "F.Cu", "DATA"),
        ],
    )
    result = q.summarize_copper_by_class(path)
    assert result["classes"]["power"]["nets"] == ["3V3"]
    assert result["classes"]["differential"]["length_mm"] == pytest.approx(8)
    assert result["classes"]["signal"]["nets"] == ["DATA"]


def test_audit_unrouted_excludes_tracked_and_zoned(tmp_path):
    path = write_board(
        tmp_path,
        footprints=[
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 5,
                "y": 5,
                "pads": [("1", "DATA"), ("2", "GND")],
            },
            {
                "ref": "R2",
                "value": "1k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 10,
                "y": 5,
                "pads": [("1", "DATA"), ("2", "GND")],
            },
        ],
        tracks=[((5, 5), (10, 5), 0.2, "F.Cu", "DATA")],
        zones=1,
    )
    assert q.audit_unrouted(path)["verdict"] == "ok"  # DATA routed, GND zoned
    unrouted = write_board(
        tmp_path,
        "u.kicad_pcb",
        footprints=[
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 5,
                "y": 5,
                "pads": [("1", "DATA"), ("2", "GND")],
            },
            {
                "ref": "R2",
                "value": "1k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 10,
                "y": 5,
                "pads": [("1", "DATA"), ("2", "GND")],
            },
        ],
    )
    result = q.audit_unrouted(unrouted)
    assert {i["net"] for i in result["issues"]} == {"DATA", "GND"}


# ---------------------------------------------------------------------------
# Pattern instantiation + composite verdict
# ---------------------------------------------------------------------------


def test_plan_pattern_instantiation_maps_power_and_ground():
    plan = q.plan_pattern_instantiation(
        "i2c_bus", origin_x=100, origin_y=50, power_net="+5V", ground_net="GND"
    )
    assert plan["success"] is True and len(plan["components"]) == 2
    assert plan["components"][0]["position"] == {"x": 100.0, "y": 50.0}
    assert plan["components"][0]["nets"] == {"1": "SCL", "2": "+5V"}
    assert plan["components"][1]["nets"] == {"1": "SDA", "2": "+5V"}
    assert plan["unmapped_wiring"] == []
    assert q.plan_pattern_instantiation("nope")["success"] is False
    # Every pattern must produce a usable plan with no orphan wiring.
    for name in q.list_patterns()["patterns"]:
        p = q.plan_pattern_instantiation(name["name"])
        assert p["success"] is True and not p["unmapped_wiring"], name


def test_summarize_review_verdicts():
    clean = {
        "erc": {"ran": True, "errors": 0, "warnings": 0},
        "drc": {"ran": True, "errors": 0, "warnings": 0},
        "placement": {"ran": True, "score": 95},
    }
    assert q.summarize_review(clean)["verdict"] == "PASS"
    assert q.summarize_review({**clean, "drc": {"ran": True, "errors": 1}})["verdict"] == "FAIL"
    assert (
        q.summarize_review({**clean, "drc": {"ran": True, "errors": 0, "warnings": 2}})["verdict"]
        == "REVIEW"
    )
    assert q.summarize_review({"erc": {"ran": False}})["verdict"] == "INCOMPLETE"
    # Definite error beats incomplete; placement < 80 is a fab error, review warning.
    assert (
        q.summarize_review({"erc": {"ran": True, "errors": 1}, "drc": {"ran": False}})["verdict"]
        == "FAIL"
    )
    low = {"placement": {"ran": True, "score": 70}}
    assert q.summarize_review(low, mode="review")["issues"][0]["severity"] == "warning"
    assert q.summarize_review(low, mode="fab")["issues"][0]["severity"] == "error"


# ---------------------------------------------------------------------------
# Delegation batch: profile, preflight, apply-pattern params, context
# ---------------------------------------------------------------------------


def test_project_profile_defaults_override_and_bad_file(tmp_path):
    assert q.load_project_profile(tmp_path) == {
        **q.PROFILE_DEFAULTS,
        "source": None,
        "profile_error": None,
    }
    target = q.profile_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text(
        '{"powerNet": "+5V", "decouplingMaxMm": 3.0, "extra": "ignored"}', encoding="utf-8"
    )
    loaded = q.load_project_profile(tmp_path)
    assert loaded["powerNet"] == "+5V" and loaded["decouplingMaxMm"] == 3.0
    assert loaded["groundNet"] == "GND" and loaded["profile_error"] is None
    target.write_text("{not json", encoding="utf-8")
    loaded = q.load_project_profile(tmp_path)
    assert loaded["powerNet"] == "+3V3" and loaded["profile_error"]


def test_validate_profile_update():
    assert q.validate_profile_update({"powerNet": "+12V"}) is None
    assert q.validate_profile_update({"placementPassScore": 120})
    assert q.validate_profile_update({"powerNet": ""})
    assert q.validate_profile_update({"decouplingMaxMm": 0})
    assert q.validate_profile_update({"unknown_key": 1}) is None


def test_summarize_preflight_verdicts():
    ok = {"pcbnew": {"ok": True, "required": True}, "jlcpcb_db": {"ok": True, "required": False}}
    assert q.summarize_preflight(ok)["verdict"] == "ok"
    degraded = {
        "pcbnew": {"ok": True, "required": True},
        "jlcpcb_db": {"ok": False, "required": False},
    }
    result = q.summarize_preflight(degraded)
    assert result["verdict"] == "degraded" and result["degraded"] == ["jlcpcb_db"]
    blocked = {
        "pcbnew": {"ok": False, "required": True},
        "jlcpcb_db": {"ok": False, "required": False},
    }
    result = q.summarize_preflight(blocked)
    assert result["verdict"] == "blocked" and result["blocking"] == ["pcbnew"]


def test_find_lock_files(tmp_path):
    assert q.find_lock_files(tmp_path) == []
    (tmp_path / "test.kicad_pro.lck").write_text("", encoding="utf-8")
    assert len(q.find_lock_files(tmp_path)) == 1


def test_apply_pattern_params():
    plan = q.plan_pattern_instantiation("led_series", power_net="+5V", ground_net="GND")
    params = q.apply_pattern_params(plan, "/tmp/x.kicad_sch")
    assert params["schematicPath"] == "/tmp/x.kicad_sch"
    assert params["components"] == plan["components"]
    assert params["components"][1]["nets"]["1"] == "+5V"  # series resistor on the power rail
    assert params["components"][0]["nets"]["2"] == "GND"  # LED cathode


def test_summarize_board_and_schematic_context(tmp_path):
    board = write_board(
        tmp_path,
        footprints=[
            {"ref": "U1", "value": "MCU", "lib_id": "Package_DIP:DIP-8", "x": 10, "y": 10},
            {"ref": "C1", "value": "100n", "lib_id": "Capacitor_SMD:C_0603", "x": 12, "y": 10},
        ],
        tracks=[((0, 0), (1, 0), 0.25, "F.Cu", "GND")],
        zones=1,
    )
    ctx = q.summarize_board_context(board)
    assert ctx["footprint_count"] == 2 and ctx["references"] == ["C1", "U1"]
    assert ctx["outline_found"] is True and ctx["zone_count"] == 1 and ctx["track_count"] == 1
    sch = tmp_path / "test.kicad_sch"
    sch.write_text(
        schematic_text(
            [
                ("U1", "MCU", "Package_DIP:DIP-8", "Device:MCU"),
                ("C1", "100n", "Capacitor_SMD:C_0603", "Device:C"),
                ("C2", "100n", "Capacitor_SMD:C_0603", "Device:C"),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sctx = q.summarize_schematic_context(sch)
    assert sctx["component_count"] == 3
    assert sctx["components_by_value"]["100n"] == 2
