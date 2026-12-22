"""export_jlcpcb_package: the files JLCPCB's order form takes, and what is wrong with them.

Expected values are worked out by hand from JLCPCB's file rules: a Gerber zip
with Excellon drill files, a BOM with Comment / Designator / Footprint / LCSC
Part #, and a CPL with Designator / Mid X / Mid Y / Layer / Rotation in mm.
"""

from __future__ import annotations

import csv
import json
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import jlcpcb_package as j  # noqa: E402
from commands import manufacturing as m  # noqa: E402
from commands import quality_handlers  # noqa: E402
from utils.kicad_cli import resolve_kicad_cli  # noqa: E402

needs_kicad = pytest.mark.skipif(resolve_kicad_cli() is None, reason="kicad-cli not installed")


def placed(ref, x=1.0, y=-2.0, rot=0.0, side="top"):
    """One line of KiCad's position file."""
    return {"Ref": ref, "PosX": f"{x:f}", "PosY": f"{y:f}", "Rot": f"{rot:f}", "Side": side}


def part(ref, value="10k", footprint="R:R_0603_1608Metric", lcsc="C25804", dnp="", off=""):
    """One line of KiCad's parts list."""
    names = ("Reference", "Value", "Footprint", "DNP", "Off board", "LCSC")
    return dict(zip(names, (ref, value, footprint, dnp, off, lcsc)))


def on_board(ref, *attributes):
    return {"reference": ref, "attributes": set(attributes)}


def lists(positions, parts, footprints=None):
    if footprints is None:
        footprints = [on_board(p["Ref"], "smd") for p in positions]
    return j.assembly_lists(positions, parts, footprints)


def test_equal_parts_share_one_bom_line_in_natural_order():
    result = lists(
        [placed("R10"), placed("R2"), placed("C1"), placed("R1")],
        [
            part("R10"),
            part("R2"),
            part("C1", "100nF", "Capacitor_SMD:C_0603_1608Metric", "C14663"),
            part("R1"),
        ],
    )
    assert result["bom"] == [
        ["100nF", "C1", "C_0603_1608Metric", "C14663"],
        ["10k", "R1,R2,R10", "R_0603_1608Metric", "C25804"],
    ]
    assert result["issues"] == [] and result["not_placed"] == []


def test_the_same_value_with_another_part_number_gets_its_own_line():
    result = lists([placed("R1"), placed("R2")], [part("R1"), part("R2", lcsc="C99")])
    assert [line[1:] for line in result["bom"]] == [
        ["R1", "R_0603_1608Metric", "C25804"],
        ["R2", "R_0603_1608Metric", "C99"],
    ]


def test_cpl_lines_use_jlcpcbs_layers_and_rotations():
    result = lists(
        [
            placed("U1", 85.936557, -65.15, 90, "top"),
            placed("R1", 10, -20, -90, "top"),
            # Seen from above, a part on the back is mirrored: 180 - 30.
            placed("R2", 10.5, -20.25, 30, "bottom"),
            placed("R3", 11, -21, 270, "bottom"),
        ],
        [part("U1", "NT3H"), part("R1"), part("R2"), part("R3")],
    )
    assert result["cpl"] == [
        ["R1", "10.0000", "-20.0000", "Top", "270"],
        ["R2", "10.5000", "-20.2500", "Bottom", "150"],
        ["R3", "11.0000", "-21.0000", "Bottom", "270"],
        ["U1", "85.9366", "-65.1500", "Top", "90"],
    ]


def test_a_rotation_keeps_its_fraction():
    result = lists([placed("R1", rot=22.5)], [part("R1")])
    assert result["cpl"][0][4] == "22.5"


@pytest.mark.parametrize(
    "row, footprint, reason",
    [
        (part("C3", dnp="DNP"), on_board("C3", "smd"), "marked do not populate"),
        (part("C3"), on_board("C3", "smd", "dnp"), "marked do not populate"),
        (part("C3", "DNP"), on_board("C3", "smd"), "its value says DNP"),
    ],
)
def test_parts_left_empty_are_in_neither_list(row, footprint, reason):
    result = lists(
        [placed("C3"), placed("R1")], [row, part("R1")], [footprint, on_board("R1", "smd")]
    )
    assert [line[0] for line in result["cpl"]] == ["R1"]
    assert [line[1] for line in result["bom"]] == ["R1"]
    assert result["not_placed"] == [{"reference": "C3", "reason": reason}]
    assert result["issues"] == []


def test_a_part_kept_out_of_the_position_file_is_not_in_the_bom_either():
    # A copper antenna: a symbol and a footprint, but nothing to pick and place.
    result = lists(
        [placed("R1")],
        [part("AE1", "coil", "NetTie:NetTie-2", ""), part("R1")],
        [on_board("AE1", "exclude_from_pos_files"), on_board("R1", "smd")],
    )
    assert [line[1] for line in result["bom"]] == ["R1"]
    assert result["not_placed"] == [{"reference": "AE1", "reason": "excluded from position files"}]
    assert result["issues"] == []


def test_a_part_the_schematic_keeps_off_the_board_is_not_missing_there():
    screw = part("M7", "screw", lcsc="", off="Excluded from board")
    result = lists([placed("R1")], [screw, part("R1")])
    assert result["not_placed"] == [{"reference": "M7", "reason": "excluded from the board"}]
    assert result["issues"] == []


def test_mounting_holes_are_not_parts():
    hole = on_board("H1", "board_only", "exclude_from_pos_files", "exclude_from_bom")
    result = lists([placed("R1")], [part("R1")], [hole, on_board("R1", "smd")])
    assert result["not_placed"] == [] and result["issues"] == []


def test_a_missing_or_malformed_part_number_is_reported():
    result = lists(
        [placed("U1"), placed("R1"), placed("R2")],
        [part("U1", lcsc=""), part("R1", lcsc="25804"), part("R2", lcsc=" c25804 ")],
    )
    assert [(i["kind"], i["references"]) for i in result["issues"]] == [
        ("missing_lcsc", ["U1"]),
        ("invalid_lcsc", ["R1"]),
    ]
    # Still in the list: JLCPCB lets you pick the part by hand.
    assert ["10k", "U1", "R_0603_1608Metric", ""] in result["bom"]
    assert ["10k", "R2", "R_0603_1608Metric", "C25804"] in result["bom"]


def test_parts_in_only_one_of_the_two_lists_are_reported():
    result = lists(
        [placed("R1"), placed("TP1")],
        [part("R1"), part("R9")],
        [on_board("R1", "smd"), on_board("TP1", "smd")],
    )
    assert [(i["kind"], i["references"]) for i in result["issues"]] == [
        ("not_in_bom", ["TP1"]),
        ("not_on_board", ["R9"]),
    ]
    assert [line[0] for line in result["cpl"]] == ["R1"]
    assert [line[1] for line in result["bom"]] == ["R1"]


def test_a_footprint_without_a_reference_is_named_as_such():
    result = lists([placed("R1"), placed("")], [part("R1")])
    assert [(i["kind"], i["references"]) for i in result["issues"]] == [
        ("not_in_bom", ["(no reference)"])
    ]


def test_a_footprint_kept_out_of_the_bom_on_purpose_is_no_issue():
    result = lists(
        [placed("R1"), placed("FID1")],
        [part("R1")],
        [on_board("R1", "smd"), on_board("FID1", "smd", "exclude_from_bom")],
    )
    assert result["issues"] == []
    assert result["not_placed"] == [{"reference": "FID1", "reason": "excluded from the BOM"}]


def test_a_reference_used_twice_is_reported():
    result = lists([placed("R1"), placed("R1", 5)], [part("R1")])
    assert [(i["kind"], i["references"]) for i in result["issues"]] == [
        ("duplicate_reference", ["R1"])
    ]


def test_without_a_schematic_the_cpl_still_lists_every_part():
    result = lists([placed("R1"), placed("C3")], None, [on_board("R1"), on_board("C3", "dnp")])
    assert [line[0] for line in result["cpl"]] == ["R1"]
    assert result["bom"] is None and result["issues"] == []


# ---------------------------------------------------------------------------
# The whole package
# ---------------------------------------------------------------------------

FOUR_LAYERS = (
    '(0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) '
    '(9 "F.Adhes" user "F.Adhesive") (13 "F.Paste" user) (15 "B.Paste" user) '
    '(5 "F.SilkS" user "F.Silkscreen") (7 "B.SilkS" user "B.Silkscreen") '
    '(1 "F.Mask" user) (3 "B.Mask" user) (17 "Dwgs.User" user) (25 "Edge.Cuts" user) '
    '(35 "F.Fab" user) (39 "User.1" user)'
)


def footprint_text(ref, attributes="smd", at="10 20", layer="F.Cu", pad=""):
    side = layer[0]
    pad = pad or (
        f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "{side}.Cu" "{side}.Mask" "{side}.Paste"))'
    )
    return (
        f'(footprint "Lib:Part" (layer "{layer}") (at {at}) '
        f'(property "Reference" "{ref}" (at 0 1 0) (layer "{side}.SilkS")) '
        f'(property "Value" "10k" (at 0 -1 0) (layer "{side}.Fab")) (attr {attributes}) {pad})'
    )


def write_project(tmp_path, footprints=None):
    board = tmp_path / "card.kicad_pcb"
    footprints = footprints or [footprint_text("R1"), footprint_text("C3", "smd dnp", "14 20")]
    board.write_text(
        '(kicad_pcb (version 20241229) (generator "test") (general (thickness 1.6)) (paper "A4") '
        f"(layers {FOUR_LAYERS}) "
        '(gr_rect (start 0 0) (end 40 30) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts")) '
        + " ".join(footprints)
        + ")",
        encoding="utf-8",
    )
    sheet = tmp_path / "card.kicad_sch"
    sheet.write_text('(kicad_sch (version 20250114) (generator "test"))', encoding="utf-8")
    return board, sheet


class FakeCli:
    """Writes what kicad-cli 10 writes for the given command."""

    def __init__(self, bom=(), fail="", options="--check-zones --subtract-soldermask"):
        self.bom, self.fail, self.options, self.calls = bom, fail, options, []

    def __call__(self, args):
        self.calls.append(list(args))
        if "--help" in args:
            return {"success": True, "stdout": self.options, "stderr": ""}
        kind = args[2]
        if kind == self.fail:
            return {"success": False, "returncode": 1, "stderr": "simulated failure"}
        out = Path(args[args.index("-o") + 1])
        if kind == "gerbers":
            for layer in args[args.index("--layers") + 1].split(","):
                (out / f"card-{layer.replace('.', '_')}.gbr").write_text("%FSLAX46Y46*%\n%MOMM*%\n")
            (out / "card-job.gbrjob").write_text("{}")
        elif kind == "drill":
            for holes in ("PTH", "NPTH"):
                (out / f"card-{holes}.drl").write_text("M48\nMETRIC\n%\nM30\n")
        elif kind == "pos":
            out.write_text(
                "Ref,Val,Package,PosX,PosY,Rot,Side\n"
                '"R1","10k","R_0603",10.000000,-20.000000,90.000000,top\n'
                '"C3","1n","C_0603",14.000000,-20.000000,0.000000,top\n'
            )
        elif kind == "bom":
            labels = args[args.index("--labels") + 1].split(",")
            with out.open("w", newline="") as handle:
                writer = csv.DictWriter(handle, labels, restval="")
                writer.writeheader()
                writer.writerows(self.bom)
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}

    def args_for(self, kind):
        return next(c for c in self.calls if c[2] == kind and "--help" not in c)


def rows_of(path):
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.reader(handle))


BOM = [
    {"Reference": "R1", "Value": "10k", "Footprint": "Lib:R_0603", "LCSC Part #": "C25804"},
    {"Reference": "C3", "Value": "1n", "Footprint": "Lib:C_0603"},
]


def test_the_package_holds_the_three_files_to_upload(tmp_path):
    board, sheet = write_project(tmp_path)
    out = tmp_path / "order"
    result = j.export_jlcpcb_package(board, out, schematic_path=sheet, run_cli=FakeCli(BOM))

    assert result["success"] and result["complete"], result
    assert result["uploads"] == {
        "gerbers": "card_gerbers.zip",
        "bom": "card_BOM_JLCPCB.csv",
        "cpl": "card_CPL_JLCPCB.csv",
    }
    assert rows_of(out / "card_BOM_JLCPCB.csv") == [
        ["Comment", "Designator", "Footprint", "LCSC Part #"],
        ["10k", "R1", "R_0603", "C25804"],
    ]
    assert rows_of(out / "card_CPL_JLCPCB.csv") == [
        ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"],
        ["R1", "10.0000", "-20.0000", "Top", "90"],
    ]
    assert result["not_placed"] == [{"reference": "C3", "reason": "marked do not populate"}]
    assert result["issues"] == []


def test_the_zip_holds_the_fabrication_layers_and_both_drill_files(tmp_path):
    board, _ = write_project(tmp_path)
    out = tmp_path / "order"
    j.export_jlcpcb_package(board, out, run_cli=FakeCli())
    with zipfile.ZipFile(out / "card_gerbers.zip") as archive:
        assert sorted(archive.namelist()) == [
            "card-B_Cu.gbr",
            "card-B_Mask.gbr",
            "card-B_Paste.gbr",
            "card-B_SilkS.gbr",
            "card-Edge_Cuts.gbr",
            "card-F_Cu.gbr",
            "card-F_Mask.gbr",
            "card-F_Paste.gbr",
            "card-F_SilkS.gbr",
            "card-In1_Cu.gbr",
            "card-In2_Cu.gbr",
            "card-NPTH.drl",
            "card-PTH.drl",
        ]


def test_the_drill_files_are_excellon_with_plated_holes_apart(tmp_path):
    board, _ = write_project(tmp_path)
    cli = FakeCli()
    j.export_jlcpcb_package(board, tmp_path / "order", run_cli=cli)
    drill = cli.args_for("drill")
    assert drill[drill.index("--format") + 1] == "excellon"
    assert drill[drill.index("--excellon-units") + 1] == "mm"
    assert "--excellon-separate-th" in drill


def test_only_options_this_kicad_knows_are_used(tmp_path):
    board, _ = write_project(tmp_path)
    new, old = FakeCli(), FakeCli(options="--subtract-soldermask")
    j.export_jlcpcb_package(board, tmp_path / "new", run_cli=new)
    j.export_jlcpcb_package(board, tmp_path / "old", run_cli=old)
    assert "--check-zones" in new.args_for("gerbers")
    assert "--check-zones" not in old.args_for("gerbers")
    assert "--subtract-soldermask" in old.args_for("gerbers")


def test_a_full_folder_is_refused_and_force_leaves_old_files_out(tmp_path):
    board, _ = write_project(tmp_path)
    out = tmp_path / "order"
    out.mkdir()
    (out / "card-User_1.gbr").write_text("from an earlier export")
    refused = j.export_jlcpcb_package(board, out, run_cli=FakeCli())
    assert refused["success"] is False and "not empty" in refused["message"]

    result = j.export_jlcpcb_package(board, out, force=True, run_cli=FakeCli())
    assert result["old_files"] == ["card-User_1.gbr"]
    with zipfile.ZipFile(out / "card_gerbers.zip") as archive:
        assert "card-User_1.gbr" not in archive.namelist()
    listed = [entry["file"] for entry in json.loads((out / "manifest.json").read_text())["files"]]
    assert "card-User_1.gbr" not in listed and "card-F_Cu.gbr" in listed


@pytest.mark.parametrize("step", ["gerbers", "drill", "pos", "bom"])
def test_a_failed_step_is_named_and_its_upload_is_missing(tmp_path, step):
    board, sheet = write_project(tmp_path)
    result = j.export_jlcpcb_package(
        board, tmp_path / "order", schematic_path=sheet, run_cli=FakeCli(BOM, fail=step)
    )
    assert result["success"] is False and result["complete"] is False
    assert [f["step"] for f in result["failed_steps"]] == [step]
    assert "simulated failure" in result["failed_steps"][0]["reason"]
    lost = {"gerbers": "gerbers", "drill": "gerbers", "pos": "cpl", "bom": "bom"}[step]
    assert lost not in result["uploads"]


def test_a_named_part_number_field_is_used(tmp_path):
    board, sheet = write_project(tmp_path)
    cli = FakeCli([{"Reference": "R1", "Value": "10k", "Footprint": "L:R", "Order No": "C7"}])
    out = tmp_path / "order"
    j.export_jlcpcb_package(board, out, schematic_path=sheet, lcsc_field="Order No", run_cli=cli)
    assert rows_of(out / "card_BOM_JLCPCB.csv")[1] == ["10k", "R1", "R", "C7"]


def test_missing_input_files_are_named(tmp_path):
    board, _ = write_project(tmp_path)
    result = j.export_jlcpcb_package(tmp_path / "no.kicad_pcb", tmp_path / "a", run_cli=FakeCli())
    assert result["success"] is False and "no.kicad_pcb" in result["message"]
    result = j.export_jlcpcb_package(
        board, tmp_path / "b", schematic_path=tmp_path / "no.kicad_sch", run_cli=FakeCli()
    )
    assert result["success"] is False and "no.kicad_sch" in result["message"]


def handler():
    return quality_handlers.QualityHandlersMixin()._handle_export_jlcpcb_package


@needs_kicad
def test_kicad_really_writes_a_package_the_verifier_accepts(tmp_path):
    hole = (
        '(pad "" np_thru_hole circle (at 0 0) (size 1.2 1.2) (drill 1.2) (layers "*.Cu" "*.Mask"))'
    )
    board, _ = write_project(
        tmp_path,
        [
            footprint_text("R1", at="10 20 90"),
            footprint_text("R2", at="14 20 30", layer="B.Cu"),
            footprint_text("C3", "smd dnp", at="18 20"),
            footprint_text("H1", "exclude_from_pos_files exclude_from_bom", "30 20", pad=hole),
        ],
    )
    out = tmp_path / "order"
    result = handler()({"boardPath": str(board), "outputDir": str(out)})
    assert result["success"], result
    assert rows_of(out / "card_CPL_JLCPCB.csv")[1:] == [
        ["R1", "10.0000", "-20.0000", "Top", "90"],
        ["R2", "14.0000", "-20.0000", "Bottom", "150"],
    ]
    with zipfile.ZipFile(out / "card_gerbers.zip") as archive:
        names = archive.namelist()
        assert "T1C1.200" in archive.read("card-NPTH.drl").decode()
    assert len([n for n in names if not n.endswith(".drl")]) == 11
    assert m.verify_fab_package(out, board_path=board)["verdict"] == "PASS"
