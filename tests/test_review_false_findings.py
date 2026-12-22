"""The review reports what is wrong, not what is normal.

On every design it called supply symbols parts that are missing on the board, the
parts of sub-sheets parts that are missing in the schematic, and names nobody can
see names printed on a pad. The verdict was REVIEW whatever the design looked like.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands import quality as q  # noqa: E402
from commands import verification as v  # noqa: E402

pytestmark = pytest.mark.unit

ROOT, USE_1, USE_2 = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))


def _symbol(reference, lib_id="Device:R", on_board="yes", uses=()):
    paths = "".join(f'(path "{path}" (reference "{ref}") (unit 1))' for path, ref in uses)
    return (
        f'(symbol (lib_id "{lib_id}") (at 50 50 0) (unit 1) (in_bom yes) (on_board {on_board})'
        f' (property "Reference" "{reference}" (at 50 48 0)) (property "Value" "1k" (at 50 52 0))'
        f' (property "Footprint" "Resistor_SMD:R_0603_1608Metric" (at 50 50 0))'
        f' (instances (project "p" {paths})))'
    )


def _sheet(path, uuid, *items):
    body = "\n ".join(items)
    path.write_text(
        f'(kicad_sch (version 20250114) (generator "test") (uuid "{uuid}")\n {body}\n)\n'
    )
    return path


def _board(path, *footprints):
    path.write_text(
        '(kicad_pcb (version 20241229) (generator "test")\n' + "\n".join(footprints) + ")\n"
    )
    return path


def _footprint(reference, attr="smd", at="10 10", layer="F.Cu", name=""):
    name = name or f'(property "Reference" "{reference}" (at 0 -2 0) (layer "F.SilkS"))'
    side = layer[0]
    return (
        f'(footprint "Resistor_SMD:R_0603_1608Metric" (layer "{layer}") (at {at})\n {name}\n (attr {attr})\n'
        f' (pad "1" smd rect (at -3 0) (size 2 1) (layers "{side}.Cu" "{side}.Mask")))'
    )


@pytest.fixture
def project(tmp_path):
    (tmp_path / "p.kicad_pro").write_text("{}")

    def use(uuid):
        return (
            f'(sheet (at 20 20) (size 20 20) (uuid "{uuid}") (property "Sheetname" "{uuid[-1]}" (at 0 0 0))'
            f' (property "Sheetfile" "amp.kicad_sch" (at 0 0 0)))'
        )

    root = _sheet(
        tmp_path / "p.kicad_sch",
        ROOT,
        _symbol("R1", uses=[(f"/{ROOT}", "R1")]),
        _symbol("#PWR01", "power:GND", uses=[(f"/{ROOT}", "#PWR01")]),
        _symbol("X1", on_board="no", uses=[(f"/{ROOT}", "X1")]),
        use(USE_1),
        use(USE_2),
    )
    _sheet(
        tmp_path / "amp.kicad_sch",
        "00000000-0000-4000-8000-000000000009",
        _symbol("R2", uses=[(f"/{ROOT}/{USE_1}", "R2"), (f"/{ROOT}/{USE_2}", "R3")]),
    )
    return root


def test_a_matching_board_has_no_differences(project, tmp_path):
    """Supply symbols and off-board parts are no parts of the board; a sheet used twice gives two."""
    board = _board(tmp_path / "p.kicad_pcb", *(_footprint(r) for r in ("R1", "R2", "R3")))
    result = q.audit_sync(project, board)
    assert result["only_in_schematic"] == []
    assert result["only_on_board"] == []
    assert result["coverage"]["schematic_components"] == 3


def test_real_differences_are_still_reported(project, tmp_path):
    board = _board(
        tmp_path / "p.kicad_pcb",
        _footprint("R1"),
        _footprint("R2"),
        _footprint("R9"),
        _footprint("H1", attr="board_only exclude_from_bom"),
    )
    result = q.audit_sync(project, board)
    assert result["only_in_schematic"] == ["R3"]
    assert result["only_on_board"] == ["R9"]


@pytest.mark.parametrize(
    "name",
    [
        '(property "Reference" "R1" (at -3 0 0) (layer "F.SilkS") (hide yes))',
        '(property "Reference" "R1" (at -3 0 0) (layer "F.SilkS") hide)',
        '(fp_text user "R1" (at -3 0 0) (layer "F.SilkS") (hide yes))',
        '(property "Reference" "R1" (at -3 0 0) (layer "B.SilkS"))',
    ],
)
def test_a_name_that_is_hidden_or_on_the_other_side_is_on_no_pad(tmp_path, name):
    board = _board(tmp_path / "b.kicad_pcb", _footprint("R1", name=name))
    assert q.audit_silkscreen(board)["issues"] == []


@pytest.mark.parametrize(
    "at, angle", [("10 10", 0), ("10 10 90", 90), ("10 10 180", 180), ("40 7 45", 45)]
)
def test_a_turned_part_is_measured_where_it_is(tmp_path, at, angle):
    """The pad is 3 mm left of the part's origin, and 2 mm long in that direction."""
    on = f'(property "Reference" "R1" (at -3.8 0 {angle}) (layer "F.SilkS"))'
    beside = f'(property "Reference" "R1" (at -3 0.9 {angle}) (layer "F.SilkS"))'

    def pad(text):
        return _footprint("R1", at=at, name=text).replace("(at -3 0)", f"(at -3 0 {angle})")

    assert len(q.audit_silkscreen(_board(tmp_path / "a.kicad_pcb", pad(on)))["issues"]) == 1
    assert q.audit_silkscreen(_board(tmp_path / "b.kicad_pcb", pad(beside)))["issues"] == []


def test_the_neighbour_of_a_turned_part_counts(tmp_path):
    """R1 is turned by 90 degrees, so its pad lies 3 mm below its origin, where R2's name is printed."""
    text = '(property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))'
    board = _board(
        tmp_path / "b.kicad_pcb",
        _footprint("R1", at="10 10 90").replace("(at -3 0)", "(at -3 0 90)"),
        _footprint("R2", at="10 13", name=text),
    )
    issues = q.audit_silkscreen(board)["issues"]
    assert [(i["reference"], i["pad_reference"]) for i in issues] == [("R2", "R1")]


def test_board_only_parts_are_no_netlist_mismatch():
    """Tooling holes say themselves that the schematic does not have them."""
    pads = [{"number": "1", "net": "A"}]
    board = [
        {"reference": "R1", "attributes": ["smd"], "pads": pads},
        {"reference": "H1", "attributes": ["board_only", "exclude_from_bom"], "pads": []},
    ]
    netlist = {"R1": {"pins": {"1": "A"}}}
    assert v.compare_netlist_and_board(netlist, v.board_pin_map(board))["verdict"] == "ok"
    board[1]["attributes"] = ["through_hole"]
    result = v.compare_netlist_and_board(netlist, v.board_pin_map(board))
    assert result["only_on_board"] == ["H1"]


# A 4 x 2 mm courtyard around the part's origin, in each way footprints draw it.
COURTYARDS = {
    "lines": "(fp_line (start -2 -1) (end 2 -1) {0}) (fp_line (start 2 -1) (end 2 1) {0})"
    " (fp_line (start 2 1) (end -2 1) {0}) (fp_line (start -2 1) (end -2 -1) {0})",
    "rectangle": "(fp_rect (start -2 -1) (end 2 1) {0})",
    "polygon": "(fp_poly (pts (xy -2 -1) (xy 2 -1) (xy 2 1) (xy -2 1)) {0})",
    "lines and arcs": "(fp_line (start -1 -1) (end 1 -1) {0}) (fp_line (start -1 1) (end 1 1) {0})"
    " (fp_arc (start 1 -1) (mid 2 0) (end 1 1) {0}) (fp_arc (start -1 1) (mid -2 0) (end -1 -1) {0})",
}


def _overlaps(tmp_path, *parts):
    """The pairs of parts that score_placement reports; a part is (at, shape, side)."""
    footprints = []
    for number, (at, shape, side) in enumerate(parts, 1):
        body = COURTYARDS.get(shape, shape).format(f'(layer "{side}.CrtYd")')
        footprints.append(
            f'(footprint "Lib:Part" (layer "{side}.Cu") (at {at})\n'
            f' (property "Reference" "U{number}" (at 0 0 0) (layer "F.Fab")) {body})'
        )
    result = q.score_placement(_board(tmp_path / "c.kicad_pcb", *footprints))
    assert result["coverage"]["with_courtyard"] == len(parts)
    return [d["references"] for d in result["deductions"] if d["kind"] == "courtyard_overlap"]


@pytest.mark.parametrize("shape", list(COURTYARDS))
def test_overlapping_courtyards_are_found(tmp_path, shape):
    assert _overlaps(tmp_path, ("10 10", shape, "F"), ("13.9 10", shape, "F")) == [["U1", "U2"]]
    assert _overlaps(tmp_path, ("10 10", shape, "F"), ("14 10", shape, "F")) == []


def test_courtyards_turn_with_their_part(tmp_path):
    """Upright, U1 covers 2 mm to the left and right; turned by 90 degrees, up and down."""
    box = "rectangle"
    turned = ("10 10 90", box, "F")
    assert _overlaps(tmp_path, turned, ("10 12.9", box, "F")) == [["U1", "U2"]]
    assert _overlaps(tmp_path, turned, ("10 13.1", box, "F")) == []
    assert _overlaps(tmp_path, turned, ("12.1 10 90", box, "F")) == []
    # Side by side at 45 degrees: the upright boxes around them overlap, the parts do not.
    assert _overlaps(tmp_path, ("10 10 45", box, "F"), ("11.5 11.5 45", box, "F")) == []


def test_round_courtyards_are_round(tmp_path):
    ring = "(fp_circle (center 0 0) (end 2 0) {0})"
    assert _overlaps(tmp_path, ("10 10", ring, "F"), ("13 13", ring, "F")) == []
    assert _overlaps(tmp_path, ("10 10", ring, "F"), ("12.7 12.7", ring, "F")) == [["U1", "U2"]]


def test_parts_on_opposite_sides_do_not_collide(tmp_path):
    box = "rectangle"
    assert _overlaps(tmp_path, ("10 10", box, "F"), ("10 10", box, "B")) == []


@pytest.fixture
def nets(tmp_path, monkeypatch):
    """The answer of get_net_connections for a sheet where the label VOUT is on R1 and U1."""
    import kicad_interface as ki
    from commands import wire_connectivity
    from utils import kicad_netlist

    by_label = {"VOUT": [{"component": "R1", "pin": "1"}, {"component": "U1", "pin": "6"}]}
    kicad = kicad_netlist.Netlist(
        pad_nets={
            ("R1", "1"): "/VOUT",
            ("U1", "6"): "/VOUT",
            ("R1", "2"): "Net-(D1-A)",
            ("D1", "2"): "Net-(D1-A)",
            ("U2", "3"): "/MCU/ADC7{slash}PB6",
        }
    )
    monkeypatch.setattr(ki.SchematicManager, "load_schematic", lambda path: object())
    monkeypatch.setattr(
        wire_connectivity, "get_connections_for_net", lambda s, p, name: by_label.get(name, [])
    )
    monkeypatch.setattr(kicad_netlist, "export_netlist", lambda cli, path: kicad)
    interface = ki.KiCADInterface.__new__(ki.KiCADInterface)
    monkeypatch.setattr(ki.KiCADInterface, "_find_kicad_cli_static", staticmethod(lambda: "cli"))

    def ask(name):
        return interface._handle_get_net_connections({"schematicPath": "a", "netName": name})

    return ask


@pytest.mark.parametrize(
    "name, pins",
    [
        ("VOUT", ["R1/1", "U1/6"]),
        ("/VOUT", ["R1/1", "U1/6"]),
        ("Net-(D1-A)", ["D1/2", "R1/2"]),
        ("/MCU/ADC7/PB6", ["U2/3"]),
    ],
)
def test_a_net_is_found_by_every_name_kicad_shows(nets, name, pins):
    answer = nets(name)
    assert answer["success"] is True
    assert sorted(f"{c['component']}/{c['pin']}" for c in answer["connections"]) == pins


def test_a_net_that_does_not_exist_is_an_error(nets):
    """An empty list read as: nothing is connected."""
    answer = nets("VOUTT")
    assert answer["success"] is False
    assert "VOUTT" in answer["message"] and "/VOUT" in answer["message"]
