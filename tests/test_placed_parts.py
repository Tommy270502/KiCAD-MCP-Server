"""The parts report shared by batch_add_components, get_schematic_pin_locations and
get_schematic_component: every pin with number, name, position and side.

batch_add_components computed the snapped position and (on request) the pins, but
the model asked get_schematic_pin_locations once per part afterwards, because the
pins were off by default, came from every unit of the symbol, and carried float
noise.
"""

import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).parent))

from commands.placed_parts import read_parts  # noqa: E402
from commands.schematic_batch import SchematicBatchCommands  # noqa: E402
from utils.points import xy  # noqa: E402

pytestmark = pytest.mark.unit


def _pin(number: str, name: str, x: float, y: float, angle: int) -> str:
    return (
        f"(pin passive line (at {x} {y} {angle}) (length 2.54)"
        f' (name "{name}" (effects (font (size 1.27 1.27))))'
        f' (number "{number}" (effects (font (size 1.27 1.27)))))'
    )


_FIELDS = (
    '(property "Reference" "{r}" (at 0 0 0) (effects (font (size 1.27 1.27))))'
    '(property "Value" "{v}" (at 0 0 0) (effects (font (size 1.27 1.27))))'
    '(property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))'
)

# demo:CHIP has pins on all four sides; demo:DUAL has two units with one pin each.
LIBS = (
    '(symbol "demo:CHIP" (in_bom yes) (on_board yes)'
    + _FIELDS.format(r="U", v="CHIP")
    + '(symbol "CHIP_1_1"'
    + _pin("1", "VIN", -10.16, 2.54, 0)
    + _pin("2", "EN", -10.16, -2.54, 0)
    + _pin("3", "OUT", 10.16, 2.54, 180)
    + _pin("4", "VCC", 0, 10.16, 270)
    + _pin("5", "~", 0, -10.16, 90)
    + "))"
    '(symbol "demo:DUAL" (in_bom yes) (on_board yes)'
    + _FIELDS.format(r="U", v="DUAL")
    + '(symbol "DUAL_1_1"'
    + _pin("1", "A", -5.08, 0, 0)
    + ')(symbol "DUAL_2_1"'
    + _pin("2", "B", -5.08, 0, 0)
    + "))"
)


def _sheet(tmp_path: Path, body: str = "") -> Path:
    path = tmp_path / "demo.kicad_sch"
    path.write_text(
        '(kicad_sch (version 20250114) (generator "test")'
        ' (uuid "aaaaaaaa-0000-0000-0000-000000000001") (paper "A4")\n'
        f"  (lib_symbols {LIBS})\n{body}\n"
        '  (sheet_instances (path "/" (page "1")))\n)\n',
        encoding="utf-8",
    )
    return path


def _placed(ref: str, lib: str, x: float, y: float, rot: int = 0, unit: int = 1, extra="") -> str:
    return (
        f'(symbol {extra} (lib_id "{lib}") (at {x} {y} {rot}) (unit {unit})'
        f' (uuid "bbbbbbbb-0000-0000-0000-0000{hash((ref, unit)) % 10**8:08d}")'
        + _FIELDS.format(r=ref, v="X")
        + ")"
    )


def _sides(part) -> dict:
    return {p.number: p.side for p in part.pins}


def test_every_pin_has_its_side_as_drawn(tmp_path: Path) -> None:
    [part] = read_parts(_sheet(tmp_path, _placed("U1", "demo:CHIP", 50.8, 50.8)))
    assert _sides(part) == {"1": "left", "2": "left", "3": "right", "4": "top", "5": "bottom"}
    vin = part.pins[0]
    assert (vin.number, vin.name, vin.x, vin.y) == ("1", "VIN", 40.64, 48.26)
    assert part.pins[4].name == "", "KiCad's ~ is no name"


def test_the_side_turns_with_the_part(tmp_path: Path) -> None:
    [part] = read_parts(_sheet(tmp_path, _placed("U1", "demo:CHIP", 50.8, 50.8, 180)))
    assert _sides(part) == {"1": "right", "2": "right", "3": "left", "4": "bottom", "5": "top"}


def test_a_unit_reports_only_its_own_pins(tmp_path: Path) -> None:
    body = _placed("U1", "demo:DUAL", 50.8, 50.8) + _placed("U1", "demo:DUAL", 101.6, 50.8, unit=2)
    parts = read_parts(_sheet(tmp_path, body))
    assert [(p.unit, [(q.number, q.x) for q in p.pins]) for p in parts] == [
        (1, [("1", 45.72)]),
        (2, [("2", 96.52)]),
    ]


def test_no_connect_marks_are_seen(tmp_path: Path) -> None:
    body = _placed("U1", "demo:CHIP", 50.8, 50.8) + '(no_connect (at 40.64 53.34) (uuid "c"))'
    [part] = read_parts(_sheet(tmp_path, body))
    assert [p.number for p in part.pins if p.no_connect] == ["2"]


@pytest.mark.parametrize("value", [[1, 2.5], (1, 2.5), {"x": 1, "y": 2.5}])
def test_both_position_forms(value) -> None:
    assert xy(value) == [1, 2.5]


@pytest.mark.parametrize("value", [None, [1], [1, 2, 3], "1,2", {"x": 1}, ["1", "2"], [True, 1]])
def test_anything_else_is_no_position(value) -> None:
    assert xy(value) is None


def _add(path: Path, *components: dict) -> dict:
    iface = types.SimpleNamespace(
        footprint_library=types.SimpleNamespace(find_footprint=lambda name: None)
    )
    return SchematicBatchCommands(iface).batch_add_components(
        {"schematicPath": str(path), "components": list(components)}
    )


def test_batch_reports_pins_by_default(tmp_path: Path) -> None:
    result = _add(
        _sheet(tmp_path), {"symbol": "demo:CHIP", "reference": "U1", "position": {"x": 51, "y": 51}}
    )
    [entry] = result["added"]
    assert entry["requested_position"] == {"x": 51, "y": 51}
    assert entry["snapped_position"] == {"x": 50.8, "y": 50.8}
    assert entry["pins"]["1"] == {"name": "VIN", "x": 40.64, "y": 48.26, "side": "left"}
    assert result["parts"][0]["pins"][0]["side"] == "left"


def test_batch_can_leave_the_pins_out(tmp_path: Path) -> None:
    result = _add(
        _sheet(tmp_path),
        {"symbol": "demo:CHIP", "reference": "U1", "position": [50.8, 50.8], "includePins": False},
    )
    assert "pins" not in result["added"][0]
    assert result["parts"][0]["pins"] == []
    assert result["added"][0]["snapped_position"] == {"x": 50.8, "y": 50.8}


def test_batch_says_when_no_position_was_given(tmp_path: Path) -> None:
    result = _add(_sheet(tmp_path), {"symbol": "demo:CHIP", "reference": "U1"})
    assert any("U1" in w and "no position" in w for w in result["warnings"])


def test_batch_refuses_a_malformed_position(tmp_path: Path) -> None:
    result = _add(_sheet(tmp_path), {"symbol": "demo:CHIP", "reference": "U1", "position": "50,50"})
    assert result["added"] == []
    assert "[x, y]" in result["errors"][0]["error"]


def _iface():
    from kicad_interface import KiCADInterface

    return KiCADInterface.__new__(KiCADInterface)


def test_component_lookup_takes_several_and_marks_hidden_fields(tmp_path: Path) -> None:
    sheet = _sheet(tmp_path, _placed("U1", "demo:CHIP", 50.8, 50.8))
    result = _iface()._handle_get_schematic_component(
        {"schematicPath": str(sheet), "references": ["U1", "U9"]}
    )
    [part] = result["components"]
    assert part["symbol"] == "demo:CHIP"
    assert part["fields"]["Footprint"]["hidden"] is True
    assert "hidden" not in part["fields"]["Value"]
    assert "U9 not found" in result["missing"] and "U1" in result["missing"]


def test_pin_lookup_takes_several_in_the_order_asked(tmp_path: Path) -> None:
    body = _placed("U1", "demo:CHIP", 50.8, 50.8) + _placed("U2", "demo:CHIP", 101.6, 50.8)
    result = _iface()._handle_get_schematic_pin_locations(
        {"schematicPath": str(_sheet(tmp_path, body)), "references": ["U2", "U1", "U9"]}
    )
    assert [p["reference"] for p in result["parts"]] == ["U2", "U1"]
    assert "U9" in result["missing"]


def test_pin_lookup_says_which_net_and_what_is_open(tmp_path: Path) -> None:
    from utils.kicad_cli import resolve_kicad_cli

    if resolve_kicad_cli() is None:
        pytest.skip("kicad-cli not installed")
    body = (
        _placed("U1", "demo:CHIP", 50.8, 50.8)
        + '(wire (pts (xy 40.64 48.26) (xy 30.48 48.26)) (stroke (width 0) (type default)) (uuid "w1"))'
        + '(global_label "VIN" (shape input) (at 30.48 48.26 180)'
        + ' (effects (font (size 1.27 1.27))) (uuid "l1"))'
        + '(no_connect (at 40.64 53.34) (uuid "c"))'
    )
    result = _iface()._handle_get_schematic_pin_locations(
        {"schematicPath": str(_sheet(tmp_path, body)), "reference": "U1"}
    )
    pins = {p["number"]: p for p in result["parts"][0]["pins"]}
    assert pins["1"]["net"] == "VIN"
    assert pins["2"]["net"] is None and pins["2"]["noConnect"] is True
    assert pins["3"]["net"] is None and "noConnect" not in pins["3"]
    assert result["pins"]["1"] == {"x": 40.64, "y": 48.26, "name": "VIN", "angle": 180}


def test_a_failed_lookup_lists_the_parts_there_are(tmp_path: Path) -> None:
    sheet = _sheet(tmp_path, _placed("U1", "demo:CHIP", 50.8, 50.8))
    for lookup in ("pin_locations", "component"):
        result = getattr(_iface(), f"_handle_get_schematic_{lookup}")(
            {"schematicPath": str(sheet), "reference": "U7"}
        )
        assert result["success"] is False
        assert "Parts on demo.kicad_sch: U1" in result["message"]


def test_pin_locations_are_rounded_to_the_schematic_resolution(tmp_path: Path, monkeypatch) -> None:
    import commands.placed_parts as placed_parts

    monkeypatch.setattr(
        placed_parts,
        "_compute_pin_outward_directions",
        lambda symbol, pins: [(439.41999999999996, 100.33000000000001, -1, 0) for _ in pins],
    )
    [part] = read_parts(_sheet(tmp_path, _placed("U1", "demo:DUAL", 444.5, 100.33)))
    assert (part.pins[0].x, part.pins[0].y) == (439.42, 100.33)
