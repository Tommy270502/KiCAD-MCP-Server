"""Tests for saved-board layout maintenance tools (commands/board_ops.py).

Fixtures are hand-written KiCad-style S-expressions; no pcbnew involved.
"""

import json
import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import board_ops as bo  # noqa: E402
from commands import quality as q  # noqa: E402
from commands.board_ops_handlers import BoardOpsHandlersMixin  # noqa: E402

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

BOARD_TEXT = '''(kicad_pcb (version 20260206) (generator "test")
  (net 0 "")
  (net 1 "GND")
  (net 2 "+3V3")
  (net 3 "SIG")
  (net 4 "SPARE")
  (gr_rect (start 0 0) (end 40 30) (layer "Edge.Cuts") (stroke (width 0.05) (type solid)) (uuid "u-outline"))
  (footprint "Resistor_SMD:R_0603" (layer "F.Cu") (uuid "u-fp1") (at 10 10)
    (property "Reference" "R1" (at 0 1) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 0.5) (net 1 "GND"))
    (pad "2" smd rect (at 2 0) (size 1 0.5) (net 2 "+3V3")))
  (footprint "Capacitor_SMD:C_0402" (layer "F.Cu") (uuid "u-fp2") (at 20 10)
    (property "Reference" "C1" (at 0 1) (layer "F.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 0.5) (net 1 "GND"))
    (pad "2" smd rect (at 2 0) (size 1 0.5) (net 2 "+3V3")))
  (footprint "TestPoint:TestPoint" (layer "B.Cu") (uuid "u-fp3") (at 30 10)
    (property "Reference" "TP1" (at 0 1) (layer "B.SilkS"))
    (pad "1" smd rect (at 0 0) (size 1 0.5) (net 3 "SIG")))
  (segment (start 0 0) (end 10 0) (width 0.25) (layer "F.Cu") (net 1) (uuid "u-s1"))
  (segment (start 10 0) (end 10 5) (width 0.25) (layer "F.Cu") (net 1) (uuid "u-s2"))
  (segment (start 0 0) (end 5 5) (width 0.5) (layer "B.Cu") (net 1) (uuid "u-s3"))
  (segment (start 0 0) (end 8 0) (width 0.25) (layer "F.Cu") (net 2) (uuid "u-s4"))
  (segment (start 0 0) (end 4 0) (width 0.3) (layer "F.Cu") (net "SIG") (uuid "u-s5"))
  (via (at 10 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) (uuid "u-v1"))
  (via blind (at 5 5) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net 2) (uuid "u-v2"))
  (via (at 20 0) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 2) (uuid "u-v3"))
  (zone (net 1) (net_name "GND") (layers "F.Cu") (polygon (pts (xy 1 1) (xy 5 1) (xy 5 5) (xy 1 5))) (uuid "u-z1"))
  (zone (uuid "u-z2") (net 2) (net_name "+3V3") (layer "B.Cu") (polygon (pts (xy 2 2) (xy 6 2) (xy 6 6) (xy 2 6))))
  (zone (layers "F.Cu" "B.Cu") (net 1) (net_name "GND") (uuid "u-z3") (polygon (pts (xy 3 3) (xy 7 3) (xy 7 7) (xy 3 7))))
)
'''


def write_board(tmp_path, text=BOARD_TEXT, name="board.kicad_pcb"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _text_segments():
    return [
        line
        for line in BOARD_TEXT.splitlines()
        if line.strip().startswith(("(segment ", "(via ", "(zone "))
    ]


# ---------------------------------------------------------------------------
# ripup_net
# ---------------------------------------------------------------------------


def test_ripup_net_removes_segments_and_vias_by_name_and_preserves_rest(tmp_path):
    path = write_board(tmp_path)
    original = path.read_bytes()

    result = bo.ripup_net(path, "GND")

    assert result["success"] is True
    assert result["removed_segments"] == 3
    assert result["removed_vias"] == 1
    assert result["length_mm_by_layer"] == {
        "B.Cu": round(math.hypot(5, 5), 4),
        "F.Cu": 15.0,
    }
    assert result["layers"] == ["B.Cu", "F.Cu"]
    assert result["written"] is True
    assert result["dryRun"] is False

    new_text = path.read_text(encoding="utf-8")
    assert "u-s1" not in new_text and "u-s2" not in new_text and "u-s3" not in new_text
    assert "u-v1" not in new_text
    # Unrelated nodes are preserved byte-for-byte.
    for line in BOARD_TEXT.splitlines():
        if any(marker in line for marker in ("u-s1", "u-s2", "u-s3", "u-v1")):
            continue
        assert line in new_text, f"unrelated line changed or removed: {line!r}"
    basic = q.parse_sexp(path)
    assert len(q.top_level(basic, "segment")) == 2
    assert len(q.top_level(basic, "via")) == 2
    assert len(q.top_level(basic, "zone")) == 3
    assert path.read_bytes() != original


def test_ripup_net_resolves_plain_name_net_reference(tmp_path):
    path = write_board(tmp_path)

    result = bo.ripup_net(path, "SIG")

    assert result["success"] is True
    assert result["removed_segments"] == 1
    assert result["removed_vias"] == 0
    assert result["length_mm_by_layer"] == {"F.Cu": 4.0}
    assert result["layers"] == ["F.Cu"]
    new_text = path.read_text(encoding="utf-8")
    assert "u-s5" not in new_text
    assert "u-s4" in new_text


def test_ripup_net_numeric_code_node_matched_by_net_name(tmp_path):
    """Request uses the name; nodes use numeric codes from the net table."""
    path = write_board(tmp_path)
    result = bo.ripup_net(path, "+3V3")
    assert result["success"] is True
    assert result["netCode"] == 2
    assert result["removed_segments"] == 1
    assert result["removed_vias"] == 2
    assert result["length_mm_by_layer"] == {"F.Cu": 8.0}
    new_text = path.read_text(encoding="utf-8")
    assert "u-s4" not in new_text and "u-v2" not in new_text and "u-v3" not in new_text
    assert "u-s1" in new_text and "u-s3" in new_text


def test_ripup_net_layer_filter_and_include_vias_false(tmp_path):
    path = write_board(tmp_path)

    filtered = bo.ripup_net(path, "GND", include_vias=False, layers=["F.Cu"])

    assert filtered["success"] is True
    assert filtered["removed_segments"] == 2
    assert filtered["removed_vias"] == 0
    assert filtered["length_mm_by_layer"] == {"F.Cu": 15.0}
    new_text = path.read_text(encoding="utf-8")
    assert "u-s1" not in new_text and "u-s2" not in new_text
    assert "u-s3" in new_text  # B.Cu, outside layer filter
    assert "u-v1" in new_text  # includeVias=false

    # includeVias=false without a layer filter removes all GND segments only.
    path2 = write_board(tmp_path, name="board2.kicad_pcb")
    result = bo.ripup_net(path2, "GND", include_vias=False)
    assert result["removed_segments"] == 3
    assert result["removed_vias"] == 0
    assert "u-v1" in path2.read_text(encoding="utf-8")


def test_ripup_net_dry_run_does_not_write(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    result = bo.ripup_net(path, "GND", dry_run=True)

    assert result["success"] is True
    assert result["dryRun"] is True
    assert result["written"] is False
    assert result["removed_segments"] == 3
    assert result["removed_vias"] == 1
    assert "Dry run" in result["note"]
    assert path.read_bytes() == before


def test_ripup_net_unknown_net_and_empty_net_fail(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    unknown = bo.ripup_net(path, "NOPE")
    assert unknown["success"] is False
    assert "Unknown net" in unknown["message"]

    empty = bo.ripup_net(path, "  ")
    assert empty["success"] is False

    none = bo.ripup_net(path, None)
    assert none["success"] is False

    assert path.read_bytes() == before


def test_ripup_net_known_net_with_no_nodes_is_success_with_note(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    result = bo.ripup_net(path, "SPARE")

    assert result["success"] is True
    assert result["removed_segments"] == 0
    assert result["removed_vias"] == 0
    assert result["written"] is False
    assert "note" in result
    assert path.read_bytes() == before


@pytest.mark.parametrize("layers", [[], "F.Cu", [""], [1]])
def test_ripup_net_rejects_bad_layers(tmp_path, layers):
    path = write_board(tmp_path)
    result = bo.ripup_net(path, "GND", layers=layers)
    assert result["success"] is False
    assert "layers" in result["message"]


# ---------------------------------------------------------------------------
# resize_net_traces
# ---------------------------------------------------------------------------


def test_resize_net_traces_rewrites_only_matching_segments(tmp_path):
    path = write_board(tmp_path)

    result = bo.resize_net_traces(path, "GND", 0.4)

    assert result["success"] is True
    assert result["changed"] == 3
    assert result["segments"] == 3
    assert result["widthMm"] == 0.4
    assert result["width_before_histogram"] == {"0.25": 2, "0.5": 1}
    assert result["written"] is True

    new_text = path.read_text(encoding="utf-8")
    assert new_text.count("(width 0.4)") == 3
    # +3V3 segment still has its original 0.25 width, byte-for-byte.
    assert '  (segment (start 0 0) (end 8 0) (width 0.25) (layer "F.Cu") (net 2) (uuid "u-s4"))' in new_text
    # Unrelated nodes unchanged.
    assert '  (segment (start 0 0) (end 4 0) (width 0.3) (layer "F.Cu") (net "SIG") (uuid "u-s5"))' in new_text
    for line in BOARD_TEXT.splitlines():
        if any(marker in line for marker in ("u-s1", "u-s2", "u-s3")):
            continue
        assert line in new_text
    parsed = q.parse_sexp(path)
    assert len(q.top_level(parsed, "segment")) == 5


def test_resize_net_traces_layer_filter(tmp_path):
    path = write_board(tmp_path)

    result = bo.resize_net_traces(path, "GND", 0.4, layers=["F.Cu"])

    assert result["success"] is True
    assert result["changed"] == 2
    assert result["segments"] == 2
    assert result["width_before_histogram"] == {"0.25": 2}
    new_text = path.read_text(encoding="utf-8")
    assert '(segment (start 0 0) (end 5 5) (width 0.5) (layer "B.Cu") (net 1) (uuid "u-s3"))' in new_text
    assert new_text.count("(width 0.4)") == 2


def test_resize_net_traces_already_at_width_is_noop(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    result = bo.resize_net_traces(path, "+3V3", 0.25)

    assert result["success"] is True
    assert result["changed"] == 0
    assert result["segments"] == 1
    assert result["written"] is False
    assert "already" in result["note"]
    assert path.read_bytes() == before


def test_resize_net_traces_dry_run_does_not_write(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    result = bo.resize_net_traces(path, "GND", 0.4, dry_run=True)

    assert result["success"] is True
    assert result["dryRun"] is True
    assert result["written"] is False
    assert result["changed"] == 3
    assert "Dry run" in result["note"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("width", [0, 0, -0.1, float("nan"), float("inf"), 20.1, 100, "0.25", None, True])
def test_resize_net_traces_rejects_bad_widths(tmp_path, width):
    path = write_board(tmp_path)
    result = bo.resize_net_traces(path, "GND", width)
    assert result["success"] is False
    assert "widthMm" in result["message"]


def test_resize_net_traces_unknown_net_fails(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()
    result = bo.resize_net_traces(path, "NOPE", 0.4)
    assert result["success"] is False
    assert "Unknown net" in result["message"]
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# remove_zone
# ---------------------------------------------------------------------------


def test_remove_zone_requires_a_selector(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()
    result = bo.remove_zone(path)
    assert result["success"] is False
    assert "selector" in result["message"]
    assert path.read_bytes() == before


def test_remove_zone_by_index_validates_range_and_summary(tmp_path):
    path = write_board(tmp_path)

    bad = bo.remove_zone(path, index=3)
    assert bad["success"] is False
    assert "out of range" in bad["message"]
    assert bo.remove_zone(path, index=-1)["success"] is False
    assert bo.remove_zone(path, index=1.5)["success"] is False
    assert bo.remove_zone(path, index=True)["success"] is False

    result = bo.remove_zone(path, index=1)

    assert result["success"] is True
    assert result["removed"] == 1
    assert result["written"] is True
    assert result["removed_summaries"] == [
        {
            "index": 1,
            "net": "+3V3",
            "layer": "B.Cu",
            "layers": ["B.Cu"],
            "bbox": [2.0, 2.0, 6.0, 6.0],
        }
    ]
    new_text = path.read_text(encoding="utf-8")
    assert "u-z1" in new_text and "u-z3" in new_text
    assert "u-z2" not in new_text
    # Unrelated node lines are untouched byte-for-byte.
    for line in BOARD_TEXT.splitlines():
        if "u-z2" in line:
            continue
        if "u-z1" in line or "u-z3" in line or "(net " in line:
            assert line in new_text
    parsed = q.parse_sexp(path)
    assert len(q.top_level(parsed, "zone")) == 2


def test_remove_zone_by_net_and_layer(tmp_path):
    by_net_path = write_board(tmp_path, name="net.kicad_pcb")
    by_net = bo.remove_zone(by_net_path, net="GND")
    assert by_net["success"] is True
    assert by_net["removed"] == 2
    assert [s["index"] for s in by_net["removed_summaries"]] == [0, 2]
    assert [s["net"] for s in by_net["removed_summaries"]] == ["GND", "GND"]
    assert "u-z2" in by_net_path.read_text(encoding="utf-8")
    assert "u-z1" not in by_net_path.read_text(encoding="utf-8")

    by_layer_path = write_board(tmp_path, name="layer.kicad_pcb")
    by_layer = bo.remove_zone(by_layer_path, layer="B.Cu")
    assert by_layer["success"] is True
    assert [s["index"] for s in by_layer["removed_summaries"]] == [1, 2]
    # Multi-layer zone summary keeps both its derived and explicit layers.
    assert by_layer["removed_summaries"][1]["layers"] == ["F.Cu", "B.Cu"]


def test_remove_zone_all_and_dry_run(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    dry = bo.remove_zone(path, all=True, dry_run=True)
    assert dry["success"] is True
    assert dry["removed"] == 3
    assert dry["dryRun"] is True
    assert dry["written"] is False
    assert path.read_bytes() == before

    result = bo.remove_zone(path, all=True)
    assert result["success"] is True
    assert result["removed"] == 3
    assert result["written"] is True
    new_text = path.read_text(encoding="utf-8")
    assert "u-z1" not in new_text and "u-z2" not in new_text and "u-z3" not in new_text
    parsed = q.parse_sexp(path)
    assert q.top_level(parsed, "zone") == []
    # Non-zone nodes preserved.
    assert len(q.top_level(parsed, "segment")) == 5
    assert len(q.top_level(parsed, "footprint")) == 3
    assert len(q.top_level(parsed, "via")) == 3


def test_remove_zone_combined_filters_can_match_nothing(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()
    result = bo.remove_zone(path, net="+3V3", layer="F.Cu")
    assert result["success"] is True
    assert result["removed"] == 0
    assert result["removed_summaries"] == []
    assert result["written"] is False
    assert "note" in result
    assert path.read_bytes() == before


def test_remove_zone_rejects_empty_selectors(tmp_path):
    path = write_board(tmp_path)
    assert bo.remove_zone(path, net="")["success"] is False
    assert bo.remove_zone(path, layer=" ")["success"] is False


# ---------------------------------------------------------------------------
# route_polyline
# ---------------------------------------------------------------------------


def test_route_polyline_inserts_segments_with_uuids(tmp_path):
    path = write_board(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = bo.route_polyline(
        path,
        "SIG",
        "F.Cu",
        0.3,
        [{"x": 0, "y": 0}, {"x": 10, "y": 0}, [10, 5]],
    )

    assert result["success"] is True
    assert result["segments"] == 2
    assert result["lengthMm"] == 15.0
    assert result["net"] == "SIG"
    assert result["netCode"] == 3
    assert result["layer"] == "F.Cu"
    assert result["widthMm"] == 0.3
    assert result["written"] is True
    assert result["dryRun"] is False
    assert len(result["uuids"]) == 2
    assert len(set(result["uuids"])) == 2
    for uuid_value in result["uuids"]:
        assert UUID_RE.fullmatch(uuid_value), uuid_value

    new_text = path.read_text(encoding="utf-8")
    # Existing text (including the net table) is preserved byte-for-byte
    # except for insertion before the root's closing parenthesis.
    close_at = original.rfind(")")
    assert new_text.startswith(original[:close_at])
    assert new_text[close_at:].endswith(")\n")

    parsed = q.parse_sexp(path)
    assert len(q.top_level(parsed, "segment")) == 7
    assert len(q.top_level(parsed, "via")) == 3  # no vias added
    assert len(q.top_level(parsed, "net")) == 5  # net table untouched
    new_segments = [
        seg for seg in q.top_level(parsed, "segment") if str(q.atom(seg, "uuid", 1)) in result["uuids"]
    ]
    assert len(new_segments) == 2
    first, second = new_segments
    assert q.coords(first, "start")[:2] == [0.0, 0.0]
    assert q.coords(first, "end")[:2] == [10.0, 0.0]
    assert q.coords(second, "start")[:2] == [10.0, 0.0]
    assert q.coords(second, "end")[:2] == [10.0, 5.0]
    for seg in new_segments:
        assert q.atom(seg, "width", 1) == 0.3
        assert q.atom(seg, "layer", 1) == "F.Cu"
        assert q.atom(seg, "net", 1) == 3


def test_route_polyline_does_not_edit_net_table_text(tmp_path):
    path = write_board(tmp_path)
    result = bo.route_polyline(path, "GND", "B.Cu", 0.5, [[0, 0], [5, 0]])
    assert result["success"] is True
    new_text = path.read_text(encoding="utf-8")
    for net_line in [line for line in BOARD_TEXT.splitlines() if line.strip().startswith("(net ")]:
        assert net_line in new_text


def test_route_polyline_dry_run_does_not_write(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    result = bo.route_polyline(
        path, "GND", "F.Cu", 0.3, [{"x": 1, "y": 1}, {"x": 2, "y": 2}], dry_run=True
    )

    assert result["success"] is True
    assert result["dryRun"] is True
    assert result["written"] is False
    assert result["segments"] == 1
    assert "Dry run" in result["note"]
    assert path.read_bytes() == before


def test_route_polyline_unknown_net_fails(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()
    result = bo.route_polyline(path, "MISSING", "F.Cu", 0.3, [[0, 0], [1, 0]])
    assert result["success"] is False
    assert "Unknown net" in result["message"]
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# KiCad 10 boards: no numbered net table, every item names its net itself
# ---------------------------------------------------------------------------


def kicad10(text):
    """The same board the way KiCad 10 writes it."""
    names = dict(re.findall(r'^  \(net (\d+) "([^"]*)"\)$', text, re.M))
    text = re.sub(r'^  \(net \d+ "[^"]*"\)\n', "", text, flags=re.M)
    text = re.sub(r' \(net_name "[^"]*"\)', "", text)
    return re.sub(r'\(net (\d+)(?: "[^"]*")?\)', lambda m: f'(net "{names[m.group(1)]}")', text)


def test_route_polyline_names_the_net_on_a_kicad_10_board(tmp_path):
    path = write_board(tmp_path, kicad10(BOARD_TEXT))
    result = bo.route_polyline(path, "SIG", "F.Cu", 0.3, [[0, 0], [10, 0], [12, 2]])
    assert result["success"] is True, result
    assert result["written"] is True and result["segments"] == 2
    added = [
        seg
        for seg in q.top_level(q.parse_sexp(path), "segment")
        if str(q.atom(seg, "uuid", 1)) in result["uuids"]
    ]
    assert [q.child(seg, "net")[1:] for seg in added] == [["SIG"], ["SIG"]]
    assert not re.search(r"\(net \d", path.read_text(encoding="utf-8"))


def test_ripup_and_resize_find_the_net_on_a_kicad_10_board(tmp_path):
    path = write_board(tmp_path, kicad10(BOARD_TEXT))
    resized = bo.resize_net_traces(path, "GND", 0.4)
    assert resized["success"] is True, resized
    assert resized["changed"] == 3
    removed = bo.ripup_net(path, "+3V3")
    assert removed["success"] is True, removed
    assert (removed["removed_segments"], removed["removed_vias"]) == (1, 2)
    left = path.read_text(encoding="utf-8")
    assert "u-s4" not in left and "u-v2" not in left and "u-v3" not in left
    assert "u-s1" in left and "u-s5" in left


def test_an_unknown_net_on_a_kicad_10_board_changes_nothing(tmp_path):
    path = write_board(tmp_path, kicad10(BOARD_TEXT))
    before = path.read_bytes()
    result = bo.route_polyline(path, "SPARE", "F.Cu", 0.3, [[0, 0], [1, 0]])
    assert result["success"] is False
    assert "Unknown net 'SPARE'" in result["message"]
    assert path.read_bytes() == before


def test_board_inventory_counts_the_nets_of_a_kicad_10_board(tmp_path):
    inv = bo.board_inventory(write_board(tmp_path, kicad10(BOARD_TEXT)))
    assert inv["netTableCount"] == 3
    assert inv["zones"]["by_net"] == {"+3V3": 1, "GND": 2}


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="needs kicad-cli")
def test_kicad_sees_the_two_pads_connected_by_the_new_trace(tmp_path):
    def pad(ref, x, y):
        return (
            f'(footprint "t:t" (layer "F.Cu") (at {x} {y}) (property "Reference" "{ref}"\n'
            '(at 0 0) (layer "F.Fab")) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "SIG")))'
        )

    edge = '(stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts")'
    path = write_board(
        tmp_path,
        '(kicad_pcb (version 20260206) (generator "t") (general (thickness 1.6)) (paper "A4")\n'
        '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user) (35 "F.Fab" user))\n'
        f"(gr_rect (start 0 0) (end 30 20) {edge})\n{pad('J1', 5, 5)}\n{pad('J2', 15, 9)}\n)\n",
    )

    def open_connections():
        out = tmp_path / "drc.json"
        command = ["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(out), str(path)]
        subprocess.run(command, check=True, capture_output=True)
        return len(json.loads(out.read_text(encoding="utf-8"))["unconnected_items"])

    assert open_connections() == 1
    result = bo.route_polyline(path, "SIG", "F.Cu", 0.25, [[5, 5], [11, 5], [15, 9]])
    assert result["success"] is True, result
    assert open_connections() == 0


@pytest.mark.parametrize(
    "points",
    [
        [{"x": 0, "y": 0}, {"x": 0, "y": 0}],
        [{"x": 0, "y": 0}, {"x": 1, "y": 0}, [1, 0]],
        [{"x": 0, "y": 0}],
        [],
        [{"x": 0}, {"x": 1, "y": 0}],
        [{"x": 0, "y": "a"}, {"x": 1, "y": 0}],
        [{"x": float("nan"), "y": 0}, {"x": 1, "y": 0}],
        "not-points",
        None,
    ],
)
def test_route_polyline_rejects_bad_points(tmp_path, points):
    path = write_board(tmp_path)
    before = path.read_bytes()
    result = bo.route_polyline(path, "GND", "F.Cu", 0.25, points)
    assert result["success"] is False
    assert "points" in result["message"] or "identical" in result["message"]
    assert path.read_bytes() == before


def test_route_polyline_rejects_bad_width_layer_and_net(tmp_path):
    path = write_board(tmp_path)
    assert bo.route_polyline(path, "GND", "F.Cu", 0, [[0, 0], [1, 0]])["success"] is False
    assert bo.route_polyline(path, "GND", "", 0.25, [[0, 0], [1, 0]])["success"] is False
    assert bo.route_polyline(path, "", "F.Cu", 0.25, [[0, 0], [1, 0]])["success"] is False


# ---------------------------------------------------------------------------
# Lock-file refusal
# ---------------------------------------------------------------------------

_MUTATORS = {
    "ripup_net": lambda path: bo.ripup_net(path, "GND"),
    "resize_net_traces": lambda path: bo.resize_net_traces(path, "GND", 0.4),
    "remove_zone": lambda path: bo.remove_zone(path, all=True),
    "route_polyline": lambda path: bo.route_polyline(
        path, "GND", "F.Cu", 0.25, [[0, 0], [1, 0]]
    ),
}


@pytest.mark.parametrize("name", sorted(_MUTATORS))
def test_mutators_refuse_when_lock_file_present(tmp_path, name):
    path = write_board(tmp_path)
    before = path.read_bytes()
    (tmp_path / "proj.kicad_pcb.lck").write_text("lock", encoding="utf-8")

    result = _MUTATORS[name](path)

    assert result["success"] is False
    assert "lock" in result["message"].lower()
    assert result.get("lock_files")
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", sorted(_MUTATORS))
def test_mutators_refuse_lock_even_for_dry_run(tmp_path, name):
    path = write_board(tmp_path)
    (tmp_path / "anything.lck").write_text("lock", encoding="utf-8")
    if name == "ripup_net":
        result = bo.ripup_net(path, "GND", dry_run=True)
    elif name == "resize_net_traces":
        result = bo.resize_net_traces(path, "GND", 0.4, dry_run=True)
    elif name == "remove_zone":
        result = bo.remove_zone(path, all=True, dry_run=True)
    else:
        result = bo.route_polyline(path, "GND", "F.Cu", 0.25, [[0, 0], [1, 0]], dry_run=True)
    assert result["success"] is False
    assert "lock" in result["message"].lower()


def test_missing_board_file_fails_cleanly(tmp_path):
    missing = tmp_path / "nope.kicad_pcb"
    for name, fn in _MUTATORS.items():
        result = fn(missing)
        assert result["success"] is False, name
        assert "Board not found" in result["message"]
    inv = bo.board_inventory(missing)
    assert inv["success"] is False
    assert "Board not found" in inv["message"]


# ---------------------------------------------------------------------------
# board_inventory
# ---------------------------------------------------------------------------


def test_board_inventory_counts_and_coverage(tmp_path):
    path = write_board(tmp_path)
    before = path.read_bytes()

    inv = bo.board_inventory(path)

    assert inv["success"] is True
    assert inv["netTableCount"] == 5
    assert inv["outline"]["found"] is True
    assert inv["outline"]["kind"] == "gr_rect"
    assert inv["outline"]["closed"] is True
    assert inv["outline"]["bbox"] == [0.0, 0.0, 40.0, 30.0]
    assert inv["outline"]["area_mm2"] == 1200.0

    assert inv["footprints"] == {"count": 3, "by_layer": {"B.Cu": 1, "F.Cu": 2}}

    assert inv["segments"]["count"] == 5
    assert inv["segments"]["length_mm_by_layer"]["F.Cu"] == 27.0
    assert inv["segments"]["length_mm_by_layer"]["B.Cu"] == pytest.approx(
        round(math.hypot(5, 5), 4), abs=1e-4
    )
    assert inv["segments"]["total_length_mm"] == pytest.approx(
        27.0 + math.hypot(5, 5), abs=1e-3
    )
    assert inv["segments"]["width_histogram"] == {"0.25": 3, "0.3": 1, "0.5": 1}

    assert inv["vias"]["count"] == 3
    assert inv["vias"]["drill_mm_histogram"] == {"0.25": 1, "0.3": 2}
    assert inv["vias"]["size_mm_histogram"] == {"0.5": 1, "0.6": 2}

    assert inv["zones"]["count"] == 3
    assert inv["zones"]["by_layer"] == {"B.Cu": 2, "F.Cu": 2}
    assert inv["zones"]["by_net"] == {"+3V3": 1, "GND": 2}

    assert inv["nets"]["with_pads_ge_2"] == [
        {"net": "+3V3", "pad_count": 2},
        {"net": "GND", "pad_count": 2},
    ]
    assert inv["nets"]["total_with_pads_ge_2"] == 2
    assert inv["nets"]["truncated"] is False

    note = inv["coverage"]["note"].lower()
    assert "file-based" in note
    assert "no drc" in note
    assert inv["coverage"]["drc"] == "not run"
    assert path.read_bytes() == before  # read-only


def test_board_inventory_closed_polygon_area_and_missing_outline(tmp_path):
    poly = (
        '(kicad_pcb (version 20260206)\n'
        '  (gr_poly (pts (xy 0 0) (xy 10 0) (xy 10 20) (xy 0 20) (xy 0 0)) (layer "Edge.Cuts"))\n'
        ")\n"
    )
    path = write_board(tmp_path, poly, name="poly.kicad_pcb")
    inv = bo.board_inventory(path)
    assert inv["outline"]["kind"] == "gr_poly"
    assert inv["outline"]["closed"] is True
    assert inv["outline"]["bbox"] == [0.0, 0.0, 10.0, 20.0]
    assert inv["outline"]["area_mm2"] == 200.0

    bare = write_board(tmp_path, "(kicad_pcb (version 20260206))\n", name="bare.kicad_pcb")
    bare_inv = bo.board_inventory(bare)
    assert bare_inv["outline"]["found"] is False
    assert bare_inv["outline"]["area_mm2"] is None
    assert bare_inv["footprints"]["count"] == 0
    assert bare_inv["segments"]["count"] == 0
    assert bare_inv["vias"]["count"] == 0
    assert bare_inv["zones"]["count"] == 0


def test_board_inventory_allowed_with_lock_file_present(tmp_path):
    path = write_board(tmp_path)
    (tmp_path / "proj.kicad_pcb.lck").write_text("lock", encoding="utf-8")
    inv = bo.board_inventory(path)
    assert inv["success"] is True
    assert inv["footprints"]["count"] == 3


# ---------------------------------------------------------------------------
# Handler wiring
# ---------------------------------------------------------------------------


class _Handler(BoardOpsHandlersMixin):
    pass


def test_handlers_wire_camel_case_params_and_dry_run(tmp_path):
    handler = _Handler()
    path = write_board(tmp_path)
    before = path.read_bytes()

    dry = handler._handle_ripup_net(
        {
            "boardPath": str(path),
            "net": "GND",
            "includeVias": False,
            "layers": ["F.Cu"],
            "dryRun": True,
        }
    )
    assert dry["success"] is True
    assert dry["removed_segments"] == 2
    assert dry["removed_vias"] == 0
    assert dry["dryRun"] is True
    assert path.read_bytes() == before

    inv = handler._handle_board_inventory({"boardPath": str(path)})
    assert inv["success"] is True
    assert inv["segments"]["count"] == 5

    missing = handler._handle_board_inventory({})
    assert missing["success"] is False
    assert "boardPath" in missing["message"]


def test_handlers_route_all_tools(tmp_path):
    handler = _Handler()
    path = write_board(tmp_path, name="rip.kicad_pcb")
    result = handler._handle_ripup_net(
        {"boardPath": str(path), "net": "GND", "dryRun": True}
    )
    assert result["success"] is True and result["removed_segments"] == 3

    result = handler._handle_resize_net_traces(
        {"boardPath": str(path), "net": "GND", "widthMm": 0.0}
    )
    assert result["success"] is False

    result = handler._handle_remove_zone({"boardPath": str(path)})
    assert result["success"] is False

    result = handler._handle_remove_zone({"boardPath": str(path), "all": True, "dryRun": True})
    assert result["success"] is True and result["removed"] == 3

    result = handler._handle_route_polyline(
        {
            "boardPath": str(path),
            "net": "GND",
            "layer": "F.Cu",
            "widthMm": 0.25,
            "points": [[0, 0], [1, 0]],
            "dryRun": True,
        }
    )
    assert result["success"] is True and result["segments"] == 1
