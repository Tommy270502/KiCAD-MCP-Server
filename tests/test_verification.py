"""Tests for commands/verification.py and commands/verification_handlers.py.

Hand-written KiCad S-expression board fixtures and CSVs; no pcbnew needed.
kicad-cli is only exercised on a failure path (nonexistent schematic) and is
replaced by a fake runner for the checked-path handler test.
"""

import csv
import sys
from pathlib import Path

import pytest
import sexpdata

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import quality as q  # noqa: E402
from commands import verification as v  # noqa: E402
from commands import verification_handlers as vh  # noqa: E402
from commands.verification_handlers import VerificationHandlersMixin  # noqa: E402

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _pad_text(pad):
    number = pad.get("number", "1")
    ptype = pad.get("type", "smd")
    shape = pad.get("shape", "rect" if ptype == "smd" else "circle")
    at = pad.get("at", [0.5, 0.0])
    size = pad.get("size", [1.0, 0.5] if ptype == "smd" else [1.6, 1.6])
    layers = pad.get(
        "layers",
        '"F.Cu" "F.Mask"' if ptype == "smd" else '"*.Cu" "*.Mask"',
    )
    drill = f" (drill {pad['drill']})" if "drill" in pad else ""
    return (
        f' (pad "{number}" {ptype} {shape} (at {at[0]} {at[1]})'
        f" (size {size[0]} {size[1]}){drill}"
        f" (layers {layers}) (net {pad.get('net_code', 0)} \"{pad.get('net', '')}\"))"
    )


def board_text(footprints, outline=((0, 0), (40, 0), (40, 30), (0, 30)), tracks=(), vias=()):
    parts = ['(kicad_pcb (version 20241211) (generator "test") (general (page 1))']
    if outline is not None:
        pts = " ".join(f"(xy {x} {y})" for x, y in outline)
        parts.append(f'(gr_poly (pts {pts}) (layer "Edge.Cuts") (width 0.05) (fill solid))')
    for fp in footprints:
        pads = "".join(_pad_text(pad) for pad in fp.get("pads", []))
        parts.append(
            f' (footprint "{fp["lib_id"]}" (layer "F.Cu") (uuid "00000000-0000-0000-0000-000000000001")'
            f' (at {fp["x"]} {fp["y"]})'
            f' (property "Reference" "{fp["ref"]}" (at 0 1) (layer "F.SilkS") (uuid "00000000-0000-0000-0000-000000000002"))'
            f' (property "Value" "{fp.get("value", "X")}" (at 0 -1) (layer "F.Fab") (uuid "00000000-0000-0000-0000-000000000003"))'
            f"{pads})"
        )
    for x1, y1, x2, y2, width, layer, net in tracks:
        parts.append(
            f' (segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) '
            f'(layer "{layer}") (net 0 "{net}"))'
        )
    for via in vias:
        parts.append(
            f' (via (at {via["x"]} {via["y"]}) (size {via["size"]}) (drill {via["drill"]}) '
            f'(layers "F.Cu" "B.Cu") (net 0 "{via.get("net", "GND")}"))'
        )
    return "\n".join(parts) + "\n)\n"


def write_board(tmp_path, name="test.kicad_pcb", **kwargs):
    path = tmp_path / name
    path.write_text(board_text(**kwargs), encoding="utf-8")
    return path


def clean_board(tmp_path, name="clean.kicad_pcb", outline=None):
    kwargs = dict(
        footprints=[
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 10,
                "y": 10,
                "pads": [
                    {"number": "1", "net": "+3V3", "at": [0, 0], "size": [1.0, 0.5]},
                    {"number": "2", "net": "GND", "at": [2, 0], "size": [1.0, 0.5]},
                ],
            },
            {
                "ref": "J1",
                "value": "Conn",
                "lib_id": "Connector:Conn_1x02",
                "x": 20,
                "y": 10,
                "pads": [
                    {
                        "number": "1",
                        "net": "+3V3",
                        "type": "thru_hole",
                        "at": [0, 0],
                        "size": [1.6, 1.6],
                        "drill": 0.8,
                    },
                    {
                        "number": "2",
                        "net": "GND",
                        "type": "thru_hole",
                        "at": [2, 0],
                        "size": [1.6, 1.6],
                        "drill": 0.8,
                    },
                ],
            },
        ],
        tracks=[
            (10, 10, 20, 10, 0.25, "F.Cu", "+3V3"),
            (20, 10, 20, 20, 0.25, "F.Cu", "GND"),
        ],
    )
    if outline is not None:
        kwargs["outline"] = outline
    return write_board(tmp_path, name, **kwargs)


def write_bom(tmp_path, rows, header=None, name="bom.csv"):
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            header or ["Designator", "Value", "Footprint", "Quantity", "LCSC"]
        )
        writer.writerows(rows)
    return path


NETLIST_SAMPLE = """
(export (version "E")
  (components
    (comp (ref "R1") (value "10k") (footprint "Resistor_SMD:R_0603_1608Metric"))
    (comp (ref "U1") (value "MCU") (footprint "Package_QFP:TQFP-32")))
  (nets
    (net (code "1") (name "+3V3")
      (node (ref "R1") (pin "1") (pintype "passive"))
      (node (ref "U1") (pin "1") (pintype "power_in")))
    (net (code "2") (name "GND")
      (node (ref "R1") (pin "2") (pintype "passive"))
      (node (ref "U1") (pin "2") (pintype "power_in")))
    (net (code "3") (name "unconnected-(U1-Pad3)")
      (node (ref "U1") (pin "3") (pintype "passive")))))
"""


# ---------------------------------------------------------------------------
# verify_netlist_consistency: pure parsing / comparison
# ---------------------------------------------------------------------------


def test_parse_netlist_export_extracts_components_pins_and_nets():
    parsed = v.parse_netlist_export(sexpdata.loads(NETLIST_SAMPLE))
    assert set(parsed) == {"R1", "U1"}
    assert parsed["R1"]["footprint"] == "Resistor_SMD:R_0603_1608Metric"
    assert parsed["R1"]["pins"] == {"1": "+3V3", "2": "GND"}
    assert parsed["U1"]["pins"] == {
        "1": "+3V3",
        "2": "GND",
        "3": "unconnected-(U1-Pad3)",
    }


def test_parse_netlist_export_supports_nested_comp_pins():
    node = sexpdata.loads(
        '(export (components (comp (ref "C1") (footprint "Capacitor_SMD:C_0402") '
        '(pin (num "1") (net "+3V3")) (pin (num "2") (net "GND")))))'
    )
    parsed = v.parse_netlist_export(node)
    assert parsed["C1"]["pins"] == {"1": "+3V3", "2": "GND"}


def test_normalize_net_name_handles_unconnected_variants():
    assert v.normalize_net_name("  GND ") == "GND"
    assert v.normalize_net_name("") == ""
    assert v.normalize_net_name(None) == ""
    assert v.normalize_net_name("unconnected-(R1-Pad2)") == ""
    assert v.normalize_net_name("no-net") == ""


def test_compare_netlist_and_board_ok():
    netlist = {"R1": {"pins": {"1": "+3V3", "2": "unconnected-(R1-Pad2)"}}}
    board = v.board_pin_map(
        [
            {
                "reference": "R1",
                "lib_id": "Resistor_SMD:R_0603",
                "pads": [
                    {"number": "1", "net": "+3V3"},
                    {"number": "2", "net": ""},
                ],
            }
        ]
    )
    result = v.compare_netlist_and_board(netlist, board)
    assert result["verdict"] == "ok"
    assert result["total_mismatches"] == 0
    assert result["mismatches"] == []
    assert result["summary"]["pins_compared"] == 2


def test_compare_netlist_and_board_reports_all_mismatch_kinds():
    netlist = {
        "R1": {"pins": {"1": "GND", "2": "unconnected-(R1-Pad2)"}},
        "R2": {"pins": {"1": "NET_A"}},
        "R4": {"pins": {"1": "NET_B"}},
    }
    board = {
        "R1": {"pads": {"1": "+3V3", "2": ""}},
        "R3": {"pads": {"1": "NET_C"}},
        "R4": {"pads": {"1": "NET_B", "2": ""}},
    }
    result = v.compare_netlist_and_board(netlist, board, limit=100)
    assert result["verdict"] == "issues"
    assert result["only_in_schematic"] == ["R2"]
    assert result["only_on_board"] == ["R3"]
    kinds = [m["kind"] for m in result["mismatches"]]
    assert kinds.count("only_in_schematic") == 1
    assert kinds.count("only_on_board") == 1
    assert kinds.count("pin_number_mismatch") == 1
    net_mismatch = next(m for m in result["mismatches"] if m["kind"] == "net_mismatch")
    assert net_mismatch == {
        "kind": "net_mismatch",
        "reference": "R1",
        "pin": "1",
        "netlist_net": "GND",
        "board_net": "+3V3",
    }
    pin_mismatch = next(m for m in result["mismatches"] if m["kind"] == "pin_number_mismatch")
    assert pin_mismatch["reference"] == "R4"
    assert pin_mismatch["board_only"] == ["2"]
    assert pin_mismatch["netlist_only"] == []
    assert result["total_mismatches"] == 4
    assert result["summary"]["pin_net_mismatches"] == 1
    assert result["summary"]["pin_number_mismatches"] == 1

    limited = v.compare_netlist_and_board(netlist, board, limit=2)
    assert len(limited["mismatches"]) == 2
    assert limited["total_mismatches"] == 4
    assert limited["truncated"] is True


# ---------------------------------------------------------------------------
# verify_netlist_consistency: handler
# ---------------------------------------------------------------------------


def test_verify_netlist_consistency_handler_incomplete_when_export_fails(tmp_path):
    board = clean_board(tmp_path)
    handler = VerificationHandlersMixin()
    result = handler._handle_verify_netlist_consistency(
        {
            "schematicPath": str(tmp_path / "does_not_exist.kicad_sch"),
            "boardPath": str(board),
        }
    )
    assert result["success"] is True
    assert result["verdict"] == "INCOMPLETE"
    assert result["mismatches"] == []
    assert result["coverage"]["netlist"] in ("failed/unavailable", "unavailable")
    assert result["coverage"]["netlist"] != "checked"


def test_verify_netlist_consistency_handler_checked_path(tmp_path, monkeypatch):
    board = write_board(
        tmp_path,
        "netlist_board.kicad_pcb",
        footprints=[
            {
                "ref": "R1",
                "value": "10k",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 10,
                "y": 10,
                "pads": [
                    {"number": "1", "net": "+3V3", "at": [0, 0]},
                    {"number": "2", "net": "GND", "at": [2, 0]},
                ],
            },
            {
                "ref": "U1",
                "value": "MCU",
                "lib_id": "Package_QFP:TQFP-32",
                "x": 20,
                "y": 15,
                "pads": [
                    {"number": "1", "net": "+3V3", "at": [0, 0]},
                    {"number": "2", "net": "GND", "at": [2, 0]},
                    {"number": "3", "net": "", "at": [4, 0]},
                ],
            },
        ],
    )
    schematic = tmp_path / "fake.kicad_sch"
    schematic.write_text("not parsed by the fake kicad-cli", encoding="utf-8")

    def fake_run(args, timeout=300):
        out = Path(args[args.index("-o") + 1])
        out.write_text(NETLIST_SAMPLE, encoding="utf-8")
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(vh, "resolve_kicad_cli", lambda: "/fake/kicad-cli")
    monkeypatch.setattr(vh, "_run_cli", fake_run)

    handler = VerificationHandlersMixin()
    result = handler._handle_verify_netlist_consistency(
        {"schematicPath": str(schematic), "boardPath": str(board), "limit": 10}
    )
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["coverage"]["netlist"] == "checked"
    assert result["summary"]["netlist_components"] == 2
    assert result["summary"]["board_footprints"] == 2
    assert result["total_mismatches"] == 0


# ---------------------------------------------------------------------------
# audit_fab_rules
# ---------------------------------------------------------------------------


def test_audit_fab_rules_clean_board_passes(tmp_path):
    result = v.audit_fab_rules(clean_board(tmp_path), "jlcpcb_2layer")
    assert result["success"] is True
    assert result["verdict"] == "PASS"
    assert result["issues"] == []
    m = result["measurements"]
    assert m["min_track_width_mm"] == pytest.approx(0.25)
    assert m["min_pth_drill_mm"] == pytest.approx(0.8)
    assert m["distinct_drill_sizes"] == 1
    assert m["drill_histogram_mm"] == {"0.8": 2}
    assert m["board_mm"] == pytest.approx([40.0, 30.0])
    assert result["coverage"]["profile_source"]
    assert any("spacing" in s for s in result["coverage"]["skipped_checks"])


def test_audit_fab_rules_flags_violations(tmp_path):
    board = write_board(
        tmp_path,
        "bad.kicad_pcb",
        footprints=[
            {
                "ref": "Q1",
                "value": "Transistor",
                "lib_id": "Package_TO_SOT:TO-92",
                "x": 5,
                "y": 15,
                "pads": [
                    {
                        "number": "1",
                        "net": "GND",
                        "type": "thru_hole",
                        "at": [0, 0],
                        "size": [1.0, 1.0],
                        "drill": 0.2,
                    },
                    {
                        "number": "2",
                        "net": "GND",
                        "type": "np_thru_hole",
                        "at": [3, 0],
                        "size": [2.0, 2.0],
                        "drill": 0.3,
                    },
                ],
            },
            {
                "ref": "U1",
                "value": "IC",
                "lib_id": "Package_SO:SOIC-8",
                "x": 0.4,
                "y": 10,
                "pads": [
                    {"number": "1", "net": "X", "at": [0, 0], "size": [1.0, 0.5]},
                ],
            },
        ],
        tracks=[
            (10, 20, 20, 20, 0.05, "F.Cu", "SIG"),
            (10, 22, 20, 22, 0.25, "F.Cu", "SIG"),
        ],
        vias=[{"x": 15, "y": 15, "size": 0.3, "drill": 0.15, "net": "GND"}],
    )
    result = v.audit_fab_rules(board, "jlcpcb_2layer")
    assert result["success"] is True
    assert result["verdict"] == "FAIL"
    kinds = {issue["kind"] for issue in result["issues"]}
    assert "track_width_below_min" in kinds
    assert "via_drill_below_min" in kinds
    assert "via_annular_ring_below_min" in kinds
    assert "pad_drill_below_min" in kinds
    assert "copper_to_edge" in kinds
    pad_drill_issues = [
        i for i in result["issues"] if i["kind"] == "pad_drill_below_min"
    ]
    assert {i["pad_type"] for i in pad_drill_issues} == {"thru_hole", "np_thru_hole"}
    assert result["measurements"]["min_via_drill_mm"] == pytest.approx(0.15)
    assert result["measurements"]["min_via_annular_ring_mm"] == pytest.approx(0.075)
    assert result["measurements"]["tracks_below_min_width"] == 1
    assert result["measurements"]["distinct_drill_sizes"] == 3


def test_audit_fab_rules_overrides_profiles_and_board_size(tmp_path):
    board = clean_board(tmp_path)
    unknown = v.audit_fab_rules(board, "no_such_profile")
    assert unknown["success"] is False
    bad_override = v.audit_fab_rules(board, "jlcpcb_2layer", {"nope": 1})
    assert bad_override["success"] is False
    strict = v.audit_fab_rules(board, "jlcpcb_2layer", {"minTrackWidthMm": 0.5})
    assert strict["success"] is True
    assert strict["verdict"] == "FAIL"
    assert any(i["kind"] == "track_width_below_min" for i in strict["issues"])
    four_layer = v.audit_fab_rules(board, "jlcpcb_4layer")
    assert four_layer["verdict"] == "PASS"
    big = clean_board(
        tmp_path,
        name="big.kicad_pcb",
        outline=((0, 0), (120, 0), (120, 30), (0, 30)),
    )
    sized = v.audit_fab_rules(big, "jlcpcb_2layer")
    assert sized["verdict"] == "REVIEW"
    assert any(
        i["kind"] == "board_exceeds_profile_size" and i["severity"] == "warning"
        for i in sized["issues"]
    )


# ---------------------------------------------------------------------------
# audit_trace_current
# ---------------------------------------------------------------------------


def test_audit_trace_current_ok_below_and_missing(tmp_path):
    req = q.calculate_trace_width(1.0, 1.0, 10.0, "external", 1.4)["min_width_mm"]
    board = write_board(
        tmp_path,
        "current.kicad_pcb",
        footprints=[],
        tracks=[
            (5, 5, 15, 5, round(req + 0.2, 4), "F.Cu", "VCC"),
            (5, 6, 15, 6, round(req - 0.2, 4), "F.Cu", "VCC"),
            (5, 7, 15, 7, round(req + 0.2, 4), "F.Cu", "GND"),
        ],
    )
    result = v.audit_trace_current(
        board,
        {"VCC": 1.0, "GND": 1.0, "NOPE": 0.5},
        copper_oz=1,
        temp_rise_c=10,
        layer_class="external",
        safety_factor=1.4,
    )
    assert result["success"] is True
    assert result["verdict"] == "issues"
    vcc = result["per_net"]["VCC"]
    assert vcc["currentA"] == 1.0
    assert vcc["requiredWidthMm"] == pytest.approx(req)
    assert vcc["routedMinWidthMm"] == pytest.approx(req - 0.2)
    assert vcc["ok"] is False
    assert vcc["segmentsBelow"] == 1
    assert result["per_net"]["GND"]["ok"] is True
    assert result["per_net"]["GND"]["segmentsBelow"] == 0
    missing = result["per_net"]["NOPE"]
    assert missing["routedMinWidthMm"] is None
    assert missing["ok"] is False
    kinds = {issue["kind"] for issue in result["issues"]}
    assert "trace_too_narrow_for_current" in kinds
    assert "net_not_found" in kinds
    assert "IPC-2221" in result["coverage"]["formula"]


def test_audit_trace_current_all_ok(tmp_path):
    req = q.calculate_trace_width(0.5, 1.0, 10.0, "external", 1.4)["min_width_mm"]
    board = write_board(
        tmp_path,
        "current_ok.kicad_pcb",
        footprints=[],
        tracks=[(5, 5, 15, 5, round(req + 0.1, 4), "F.Cu", "VCC")],
    )
    result = v.audit_trace_current(board, {"VCC": 0.5})
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["issues"] == []
    assert result["per_net"]["VCC"]["ok"] is True


def test_audit_trace_current_uses_internal_formula_for_inner_layers(tmp_path):
    req_ext = q.calculate_trace_width(1.0, 1.0, 10.0, "external", 1.4)["min_width_mm"]
    req_int = q.calculate_trace_width(1.0, 1.0, 10.0, "internal", 1.4)["min_width_mm"]
    assert req_int > req_ext
    board = write_board(
        tmp_path,
        "inner.kicad_pcb",
        footprints=[],
        tracks=[(5, 5, 15, 5, round(req_ext + 0.05, 4), "In1.Cu", "VCC")],
    )
    result = v.audit_trace_current(
        board, {"VCC": 1.0}, copper_oz=1, temp_rise_c=10, layer_class="external", safety_factor=1.4
    )
    assert result["coverage"]["boardHasInnerLayers"] is True
    assert result["per_net"]["VCC"]["requiredWidthMm"] == pytest.approx(req_int)
    assert result["per_net"]["VCC"]["ok"] is False
    assert result["per_net"]["VCC"]["segmentsBelow"] == 1


def test_audit_trace_current_handler_validates_input(tmp_path):
    board = clean_board(tmp_path)
    handler = VerificationHandlersMixin()
    empty = handler._handle_audit_trace_current(
        {"boardPath": str(board), "netCurrents": {}}
    )
    assert empty["success"] is False
    negative = handler._handle_audit_trace_current(
        {"boardPath": str(board), "netCurrents": {"GND": -1}}
    )
    assert negative["success"] is False
    ok = handler._handle_audit_trace_current(
        {
            "boardPath": str(board),
            "netCurrents": {"GND": 0.1},
            "copperOz": 1,
            "tempRiseC": 10,
            "layerClass": "external",
            "safetyFactor": 1.4,
        }
    )
    assert ok["success"] is True
    assert ok["verdict"] in ("ok", "issues")


# ---------------------------------------------------------------------------
# verify_bom_coverage
# ---------------------------------------------------------------------------


def _bom_board(tmp_path, refs=("R1", "R2", "C1")):
    return write_board(
        tmp_path,
        "bom_board.kicad_pcb",
        footprints=[
            {
                "ref": ref,
                "value": "X",
                "lib_id": "Resistor_SMD:R_0603_1608Metric",
                "x": 5 + i * 5,
                "y": 10,
                "pads": [{"number": "1", "net": "N"}],
            }
            for i, ref in enumerate(refs)
        ],
    )


def test_verify_bom_coverage_ok_and_quantity_mapping(tmp_path):
    board = _bom_board(tmp_path)
    bom = write_bom(
        tmp_path,
        [
            ["R1, R2", "10k", "Resistor_SMD:R_0603_1608Metric", "2", "C25804"],
            ["C1", "100n", "Capacitor_SMD:C_0402_1005Metric", "1", "C14663"],
        ],
    )
    result = v.verify_bom_coverage(board, bom)
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["missing_from_bom"] == []
    assert result["missing_from_board"] == []
    assert result["duplicate_refs"] == []
    assert result["quantity_issues"] == []
    assert result["rows"][0]["designators"] == ["R1", "R2"]
    assert result["rows"][0]["quantity"] == 2
    assert "parse_bom_csv" in result["coverage"]["bom_parser"]


def test_verify_bom_coverage_reports_missing_duplicates_and_quantity(tmp_path):
    board = _bom_board(tmp_path, refs=("R1", "R2", "C1", "R4"))
    bom = write_bom(
        tmp_path,
        [
            ["R1 R2", "10k", "Resistor_SMD:R_0603_1608Metric", "2", ""],
            ["C1", "100n", "Capacitor_SMD:C_0402_1005Metric", "1", ""],
            ["C1", "100n", "Capacitor_SMD:C_0402_1005Metric", "1", ""],
            ["D1", "LED", "LED_SMD:LED_0603", "1", ""],
            ["R3", "4k7", "Resistor_SMD:R_0603_1608Metric", "2", ""],
        ],
    )
    result = v.verify_bom_coverage(board, bom)
    assert result["success"] is True
    assert result["verdict"] == "issues"
    assert result["missing_from_bom"] == ["R4"]
    assert result["missing_from_board"] == ["D1", "R3"]
    assert result["duplicate_refs"] == ["C1"]
    assert result["quantity_issues"], "quantity 2 with one designator must be flagged"
    assert result["quantity_issues"][0]["kind"] == "quantity_designator_count_mismatch"
    kinds = {issue["kind"] for issue in result["issues"]}
    assert {
        "missing_from_bom",
        "missing_from_board",
        "duplicate_bom_designator",
        "quantity_designator_count_mismatch",
    } <= kinds


def test_verify_bom_coverage_does_not_miss_what_the_board_leaves_out(tmp_path):
    board = _bom_board(tmp_path, refs=("R1", "C3", "H1", "R4"))
    text = board.read_text(encoding="utf-8")
    for ref, attributes in (("C3", "smd dnp"), ("H1", "exclude_from_bom")):
        name = f'(property "Reference" "{ref}"'
        assert text.count(name) == 1
        text = text.replace(name, f"(attr {attributes}) {name}")
    board.write_text(text, encoding="utf-8")
    bom = write_bom(tmp_path, [["R1", "10k", "Resistor_SMD:R_0603_1608Metric", "1", "C25804"]])
    result = v.verify_bom_coverage(board, bom)
    assert result["missing_from_bom"] == ["R4"]
    assert result["left_out_on_board"] == ["C3", "H1"]


def test_verify_bom_coverage_unreadable_bom_is_incomplete(tmp_path):
    board = _bom_board(tmp_path)
    result = v.verify_bom_coverage(board, tmp_path / "missing.csv")
    assert result["success"] is True
    assert result["verdict"] == "INCOMPLETE"
    assert result["coverage"]["bom"] == "unreadable"

    handler = VerificationHandlersMixin()
    via_handler = handler._handle_verify_bom_coverage(
        {"boardPath": str(board), "bomPath": str(tmp_path / "missing.csv")}
    )
    assert via_handler["verdict"] == "INCOMPLETE"
    missing_board = handler._handle_verify_bom_coverage(
        {"boardPath": str(tmp_path / "missing.kicad_pcb"), "bomPath": str(tmp_path / "missing.csv")}
    )
    assert missing_board["success"] is False


def test_verify_bom_coverage_handler_ok(tmp_path):
    board = _bom_board(tmp_path)
    bom = write_bom(
        tmp_path,
        [
            ["R1;R2", "10k", "R", "2", ""],
            ["C1", "100n", "C", "1", ""],
        ],
    )
    handler = VerificationHandlersMixin()
    result = handler._handle_verify_bom_coverage(
        {"boardPath": str(board), "bomPath": str(bom)}
    )
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["missing_from_board"] == []
