"""Tests for commands/remediate.py — saved-board DRC remediation helpers.

Hand-written KiCad S-expression fixtures; no pcbnew and no dependency on any
real user board. Fiducial embedding reads the installed KiCad footprint
library (skipped if it is absent).
"""

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import quality as q  # noqa: E402
from commands import remediate as r  # noqa: E402

FP_DIR = Path(
    os.environ.get("KICAD10_FOOTPRINT_DIR")
    or (Path.home() / ".local/opt/AppDir/share/kicad/footprints")
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def board_text(extra="", outline=((0, 0), (40, 0), (40, 30), (0, 30))):
    parts = ['(kicad_pcb (version 20241211) (generator "test") (general (page 1))']
    if outline is not None:
        pts = " ".join(f"(xy {x} {y})" for x, y in outline)
        parts.append(
            f'  (gr_poly (pts {pts}) (layer "Edge.Cuts") (width 0.05) (fill solid))'
        )
    if extra:
        parts.append(extra)
    return "\n".join(parts) + "\n)\n"


def write_board(tmp_path, name="test.kicad_pcb", **kwargs):
    path = tmp_path / name
    path.write_text(board_text(**kwargs), encoding="utf-8")
    return path


def pad(number, x, y, w, h, rot=None, net=None):
    at = f"(at {x} {y}" + (f" {rot}" if rot is not None else "") + ")"
    net_part = f' (net 0 "{net}")' if net else ""
    return (
        f'(pad "{number}" smd rect {at} (size {w} {h}) '
        f'(layers "F.Cu" "F.Mask"){net_part})'
    )


def property_text(name, value, x, y, angle=0, layer="F.SilkS", justify=None, hide=False):
    justify_part = f" (justify {justify})" if justify else ""
    hide_part = " (hide yes)" if hide else ""
    return (
        f'(property "{name}" "{value}" (at {x} {y} {angle}) (layer "{layer}")'
        f'{hide_part} (uuid "00000000-0000-0000-0000-0000000000{abs(hash(name)) % 100:02d}") '
        f"(effects (font (size 1 1) (thickness 0.15)){justify_part}))"
    )


def footprint_text(ref, x, y, rot=None, pads=(), props=(), fp_texts=(), lib_id="Test:FP"):
    at = f"(at {x} {y}" + (f" {rot}" if rot is not None else "") + ")"
    body = " ".join([*props, *fp_texts, *pads])
    return (
        f'(footprint "{lib_id}" (layer "F.Cu") {at} '
        f'(uuid "00000000-0000-0000-0000-0000000000{abs(hash(ref)) % 100:02d}") '
        f"(property \"Reference\" \"{ref}\" (at 0 0 0) (layer \"F.Fab\") "
        f'(hide yes) (effects (font (size 1 1) (thickness 0.15)))) '
        f"{body})"
    )


def fp(
    ref,
    x,
    y,
    rot=None,
    pads=(),
    ref_at=(0, 0, 0),
    ref_layer="F.SilkS",
    ref_justify=None,
    value_at=(0, -3, 0),
    value_layer="F.Fab",
    fp_texts=(),
    lib_id="Test:FP",
):
    """Footprint with a Reference and Value property plus caller pads."""
    props = [
        property_text("Reference", ref, *ref_at, layer=ref_layer, justify=ref_justify),
        property_text("Value", f"{ref}_value", *value_at, layer=value_layer),
    ]
    return footprint_text(
        ref,
        x,
        y,
        rot=rot,
        pads=pads,
        props=props,
        fp_texts=fp_texts,
        lib_id=lib_id,
    )


def use_real_footprints(monkeypatch):
    if not (FP_DIR / "Fiducial.pretty/Fiducial_1mm_Mask2mm.kicad_mod").is_file():
        pytest.skip(f"KiCad footprint library not found at {FP_DIR}")
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(FP_DIR))


# ---------------------------------------------------------------------------
# add_fiducials
# ---------------------------------------------------------------------------


def test_add_fiducials_explicit_positions_parse_and_fields(tmp_path, monkeypatch):
    use_real_footprints(monkeypatch)
    path = write_board(
        tmp_path,
        extra=fp("R1", 20, 20, pads=[pad("1", 0, 0, 1, 0.5)]),
    )

    result = r.add_fiducials(
        path,
        positions=[{"x": 5, "y": 5}, {"x": 35, "y": 25}],
        dry_run=False,
    )

    assert result["success"] is True, result
    assert result["count"] == 2
    assert [f["reference"] for f in result["fixtures"]] == ["FID1", "FID2"]
    assert result["fixtures"][0]["footprint"] == "Fiducial:Fiducial_1mm_Mask2mm"
    assert result["fixtures"][0]["x"] == 5 and result["fixtures"][0]["y"] == 5
    assert result["dryRun"] is False

    # Output parses with the shared parser and exposes valid footprints.
    board = q.parse_sexp(path)
    fps = {f["reference"]: f for f in q.board_footprints(board)}
    assert "R1" in fps and "FID1" in fps and "FID2" in fps
    fid1 = fps["FID1"]
    assert fid1["lib_id"] == "Fiducial:Fiducial_1mm_Mask2mm"
    assert fid1["value"] == "Fiducial_1mm_Mask2mm"
    assert fid1["at"] == [5.0, 5.0]
    assert fid1["layer"] == "F.Cu"
    assert fid1["pads"] and all(p["net"] == "" for p in fid1["pads"])

    text = path.read_text(encoding="utf-8")
    assert '(property "Reference" "FID1"' in text
    assert "(hide yes)" in text
    assert "(attr smd exclude_from_pos_files exclude_from_bom)" in text
    # Existing footprint text is untouched.
    assert 'property "Value" "R1_value"' in text


def test_add_fiducials_auto_corners_and_dry_run(tmp_path, monkeypatch):
    use_real_footprints(monkeypatch)
    path = write_board(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = r.add_fiducials(path, dry_run=True)

    assert result["success"] is True, result
    assert result["count"] == 3
    assert [f["reference"] for f in result["fixtures"]] == ["FID1", "FID2", "FID3"]
    coords = [(f["x"], f["y"]) for f in result["fixtures"]]
    assert coords == [(3, 3), (37, 3), (3, 27)]
    assert result["dryRun"] is True
    assert path.read_text(encoding="utf-8") == original


def test_add_fiducials_no_outline_errors(tmp_path, monkeypatch):
    use_real_footprints(monkeypatch)
    path = write_board(tmp_path, outline=None)
    result = r.add_fiducials(path)
    assert result["success"] is False
    assert "outline" in result["message"].lower()
    assert q.parse_sexp(path)  # still parseable / untouched


def test_add_fiducials_uses_next_unused_fid_number(tmp_path, monkeypatch):
    use_real_footprints(monkeypatch)
    existing = fp("FID2", 10, 10, lib_id="Fiducial:Fiducial_1mm_Mask2mm") + "\n" + fp(
        "FID5", 20, 10, lib_id="Fiducial:Fiducial_1mm_Mask2mm"
    )
    path = write_board(tmp_path, extra=existing)

    result = r.add_fiducials(path, positions=[{"x": 5, "y": 5}], dry_run=True)

    assert result["success"] is True, result
    assert result["fixtures"][0]["reference"] == "FID6"
    assert set(result["existing_fiducials"]) == {"FID2", "FID5"}
    assert "not idempotent" in result["coverage"]["note"]


def test_add_fiducials_missing_library_error(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(tmp_path / "no_such_footprints"))
    path = write_board(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = r.add_fiducials(path, positions=[{"x": 5, "y": 5}])

    assert result["success"] is False
    assert "Fiducial.pretty" in result["message"]
    assert "KICAD10_FOOTPRINT_DIR" in result["message"]
    assert path.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# mirror_back_side_text
# ---------------------------------------------------------------------------


def mirror_fixture(tmp_path):
    extra = "\n".join(
        [
            '(gr_text "back_no_justify" (at 5 5 0) (layer "B.Cu") '
            '(effects (font (size 1 1) (thickness 0.15))) '
            '(uuid "00000000-0000-0000-0000-000000000101"))',
            '(gr_text "back_with_justify" (at 6 6 0) (layer "B.SilkS") '
            '(effects (font (size 1 1) (thickness 0.15)) (justify left)) '
            '(uuid "00000000-0000-0000-0000-000000000102"))',
            '(gr_text "back_already_mirrored" (at 7 7 0) (layer "B.Cu") '
            '(effects (font (size 1 1) (thickness 0.15)) (justify mirror)) '
            '(uuid "00000000-0000-0000-0000-000000000103"))',
            '(gr_text "front_text" (at 8 8 0) (layer "F.Cu") '
            '(effects (font (size 1 1) (thickness 0.15))) '
            '(uuid "00000000-0000-0000-0000-000000000104"))',
            fp(
                "R1",
                20,
                20,
                pads=[pad("1", 0, 0, 1, 0.5)],
                ref_layer="B.SilkS",
                value_layer="B.Fab",
                fp_texts=[
                    '(fp_text user "back_user" (at 0 2 0) (layer "B.SilkS") '
                    "(effects (font (size 1 1) (thickness 0.15))))"
                ],
            ),
        ]
    )
    return write_board(tmp_path, extra=extra)


def test_mirror_back_side_text_changes_only_unmirrored_back_text(tmp_path):
    path = mirror_fixture(tmp_path)
    original = path.read_text(encoding="utf-8")

    preview = r.mirror_back_side_text(path, dry_run=True)
    assert preview["success"] is True, preview
    assert preview["count"] == 5
    assert preview["dryRun"] is True
    assert path.read_text(encoding="utf-8") == original

    result = r.mirror_back_side_text(path)
    assert result["success"] is True, result
    assert result["count"] == 5
    layers_changed = sorted(c["layer"] for c in result["changed"])
    assert layers_changed == ["B.Cu", "B.Fab", "B.SilkS", "B.SilkS", "B.SilkS"]
    assert any(s["reason"] == "already_mirrored" for s in result["skipped"])

    # Whole file still parses.
    board = q.parse_sexp(path)
    assert q.head(board) == "kicad_pcb"

    text = path.read_text(encoding="utf-8")
    assert '(justify left mirror)' in text
    # Front-side text remained exactly as it was.
    assert (
        '(gr_text "front_text" (at 8 8 0) (layer "F.Cu") '
        '(effects (font (size 1 1) (thickness 0.15))) '
        '(uuid "00000000-0000-0000-0000-000000000104"))'
    ) in text
    # Already-mirrored stays single (no duplicate mirror token).
    assert text.count('(justify mirror)') >= 1
    assert "(justify mirror mirror)" not in text
    # Reference property on B.SilkS got mirror added.
    r1_start = text.index('(property "Reference" "R1"')
    r1_segment = text[r1_start : r1_start + 400]
    assert "(justify mirror)" in r1_segment
    # Value property on B.Fab got mirror added too.
    val_start = text.index('(property "Value" "R1_value"')
    assert "(justify mirror)" in text[val_start : val_start + 400]

    # Idempotent on a second pass.
    second = r.mirror_back_side_text(path)
    assert second["success"] is True
    assert second["count"] == 0
    assert path.read_text(encoding="utf-8") == text


def test_mirror_back_side_text_creates_effects_when_missing(tmp_path):
    path = write_board(
        tmp_path,
        extra='(gr_text "bare" (at 1 1 0) (layer "B.Cu") '
        '(uuid "00000000-0000-0000-0000-000000000201"))',
    )
    result = r.mirror_back_side_text(path)
    assert result["success"] is True, result
    assert result["count"] == 1
    assert result["changed"][0]["action"] == "added_effects"
    text = path.read_text(encoding="utf-8")
    assert "(effects (justify mirror))" in text
    assert q.head(q.parse_sexp(path)) == "kicad_pcb"


# ---------------------------------------------------------------------------
# auto_place_footprint_texts
# ---------------------------------------------------------------------------


def test_auto_place_moves_colliding_reference_and_leaves_clean_text(tmp_path):
    board_extra = "\n".join(
        [
            fp(
                "R1",
                10,
                10,
                pads=[pad("1", 0, 0, 1, 0.5)],
                ref_at=(0, 0, 45),
                ref_layer="F.SilkS",
                value_at=(0, -3, 0),
                value_layer="F.SilkS",
            ),
            fp(
                "R2",
                20,
                20,
                pads=[pad("1", 0, 0, 1, 0.5)],
                ref_at=(0, 3, 0),
                ref_layer="F.SilkS",
            ),
        ]
    )
    path = write_board(tmp_path, extra=board_extra)
    original = path.read_text(encoding="utf-8")

    preview = r.auto_place_footprint_texts(path, dry_run=True)
    assert preview["success"] is True, preview
    assert preview["count"] == 1
    assert preview["moved"][0]["reference"] == "R1"
    assert preview["moved"][0]["field"] == "Reference"
    assert preview["moved"][0]["from"] == [10.0, 10.0]
    assert preview["moved"][0]["to"] == [10.0, 9.2]
    assert preview["moved"][0]["angle_kept"] == "45"
    assert preview["unresolved"] == []
    assert path.read_text(encoding="utf-8") == original

    result = r.auto_place_footprint_texts(path)
    assert result["success"] is True, result
    assert result["count"] == 1
    assert result["dryRun"] is False

    text = path.read_text(encoding="utf-8")
    assert "(at 0 -0.8 45)" in text  # R1 Reference moved, angle kept
    # R2's clean reference text is untouched.
    r2_start = text.index('(property "Reference" "R2"')
    assert "(at 0 3 0)" in text[r2_start : r2_start + 160]
    # R1's clean Value text is untouched.
    r1_val = text.index('(property "Value" "R1_value"')
    assert "(at 0 -3 0)" in text[r1_val : r1_val + 160]
    assert q.head(q.parse_sexp(path)) == "kicad_pcb"


def test_auto_place_handles_rotated_footprint(tmp_path):
    board_extra = fp(
        "R3",
        30,
        20,
        rot=90,
        pads=[pad("1", 0, 0, 1, 1)],
        ref_at=(0, 0, 90),
        ref_layer="F.SilkS",
    )
    path = write_board(tmp_path, extra=board_extra)

    result = r.auto_place_footprint_texts(path)
    assert result["success"] is True, result
    assert result["count"] == 1, result
    entry = result["moved"][0]
    assert entry["reference"] == "R3"
    assert entry["from"] == [30.0, 20.0]
    assert entry["to"] == [30.0, 18.95]
    assert entry["to_local"] == [1.05, 0.0]
    assert entry["footprint_rotation"] == 90
    assert entry["angle_kept"] == "90"

    text = path.read_text(encoding="utf-8")
    assert "(at 1.05 0 90)" in text
    assert q.head(q.parse_sexp(path)) == "kicad_pcb"


def test_auto_place_reports_unresolved_without_valid_candidate(tmp_path):
    path = write_board(
        tmp_path,
        outline=((0, 0), (1, 0), (1, 1), (0, 1)),
        extra=fp(
            "R4",
            0.5,
            0.5,
            pads=[pad("1", 0, 0, 0.8, 0.8)],
            ref_at=(0, 0, 0),
            ref_layer="F.SilkS",
        ),
    )
    original = path.read_text(encoding="utf-8")

    result = r.auto_place_footprint_texts(path)

    assert result["success"] is True, result
    assert result["count"] == 0
    assert result["moved"] == []
    assert len(result["unresolved"]) == 1
    unresolved = result["unresolved"][0]
    assert unresolved["reference"] == "R4"
    assert unresolved["field"] == "Reference"
    assert unresolved["reason"] == "no_clear_candidate"
    assert path.read_text(encoding="utf-8") == original


def test_auto_place_fp_text_reference_value_only(tmp_path):
    path = write_board(
        tmp_path,
        extra=fp(
            "U1",
            15,
            15,
            pads=[pad("1", 0, 0, 1, 1)],
            ref_at=(0, 3, 0),
            value_at=(0, -3, 0),
            fp_texts=[
                '(fp_text reference "U1" (at 0 0 0) (layer "F.SilkS") '
                "(effects (font (size 1 1) (thickness 0.15))))",
                '(fp_text user "keep" (at 0 0 0) (layer "F.SilkS") '
                "(effects (font (size 1 1) (thickness 0.15))))",
            ],
        ),
    )
    result = r.auto_place_footprint_texts(path)
    assert result["success"] is True, result
    assert result["count"] == 1
    entry = result["moved"][0]
    assert entry["reference"] == "U1"
    assert entry["field"] == "Reference"
    assert entry["kind"] == "fp_text"
    # user fp_text is outside this tool's coverage and was not moved.
    text = path.read_text(encoding="utf-8")
    user_start = text.index('(fp_text user "keep"')
    assert "(at 0 0 0)" in text[user_start : user_start + 120]


# ---------------------------------------------------------------------------
# Lock guard + IPC guard classification
# ---------------------------------------------------------------------------


def test_lock_refusal_for_each_mutator(tmp_path, monkeypatch):
    use_real_footprints(monkeypatch)
    path = write_board(tmp_path, extra=fp("R1", 20, 20, pads=[pad("1", 0, 0, 1, 0.5)]))
    original = path.read_text(encoding="utf-8")
    lock = tmp_path / "board.kicad_pro.lck"
    lock.write_text("locked", encoding="utf-8")

    calls = [
        lambda: r.add_fiducials(path, positions=[{"x": 5, "y": 5}]),
        lambda: r.mirror_back_side_text(path),
        lambda: r.auto_place_footprint_texts(path),
        lambda: r.add_fiducials(path, dry_run=True),
    ]
    for call in calls:
        result = call()
        assert result["success"] is False
        assert "lock" in result["message"].lower()
        assert result["lock_files"] == [str(lock)]
        assert path.read_text(encoding="utf-8") == original


def test_remediate_commands_are_ipc_guarded_but_not_swig_autosaved():
    from kicad_interface import KiCADInterface

    for command in ("add_fiducials", "mirror_back_side_text", "auto_place_footprint_texts"):
        assert command in KiCADInterface._BOARD_EDITS_WITHOUT_IPC
        assert command not in KiCADInterface._BOARD_MUTATING_COMMANDS
