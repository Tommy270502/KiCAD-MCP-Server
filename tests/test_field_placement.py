"""autoplace_schematic_fields puts a part's names where they can be read.

It knew parts and labels only. On a sheet drawn with wires, names landed on
wires and ground symbols, and a library's left-justified names ran back over
the part. It also made hidden names visible and moved the first unit of a
multi-unit part only. batch_add_components had its own, simpler placement with
the same faults.
"""

import re
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.schematic_batch import SchematicBatchCommands  # noqa: E402
from commands.schematic_field_layout import SchematicFieldLayoutCommands  # noqa: E402
from commands.schematic_legibility import check_legibility, collect, overlap  # noqa: E402

pytestmark = pytest.mark.unit

FONT = "(effects (font (size 1.27 1.27)))"
LEFT = "(effects (font (size 1.27 1.27)) (justify left))"


def _pin(number: str, x: float, y: float, angle: int, length: float = 2.54) -> str:
    return (
        f"(pin passive line (at {x} {y} {angle}) (length {length})"
        f' (name "~" {FONT}) (number "{number}" {FONT}))'
    )


def _lib(name: str, body: str, pins: str, effects: str = FONT, unit: int = 1) -> str:
    short = name.split(":")[1]
    return f"""
    (symbol "{name}" (in_bom yes) (on_board yes)
      (property "Reference" "X" (at 0.635 2.54 0) {effects})
      (property "Value" "{short}" (at 0.635 -2.54 0) {effects})
      (symbol "{short}_0_1" {body})
      (symbol "{short}_1_1" {pins}))"""


LIBS = "".join(
    [
        _lib(
            "T:R",
            "(rectangle (start -1.016 -2.54) (end 1.016 2.54))",
            _pin("1", 0, 3.81, 270, 1.27) + _pin("2", 0, -3.81, 90, 1.27),
        ),
        _lib(
            "T:C",
            "(polyline (pts (xy -2.032 0.762) (xy 2.032 0.762)))"
            " (polyline (pts (xy -2.032 -0.762) (xy 2.032 -0.762)))",
            _pin("1", 0, 3.81, 270, 2.794) + _pin("2", 0, -3.81, 90, 2.794),
            LEFT,
        ),
        _lib(
            "T:U",
            "(rectangle (start -10.16 -10.16) (end 10.16 10.16))",
            _pin("8", 0, 12.7, 270)
            + _pin("4", 0, -12.7, 90)
            + "".join(_pin(str(n), 12.7, 7.62 - 2.54 * n, 180) for n in (1, 2, 3, 5)),
            LEFT,
        ),
        """
    (symbol "T:Dual" (in_bom yes) (on_board yes)
      (property "Reference" "U" (at 0 5.08 0) (effects (font (size 1.27 1.27))))
      (property "Value" "Dual" (at 0 -5.08 0) (effects (font (size 1.27 1.27))))
      (symbol "Dual_1_1" (rectangle (start -5.08 -5.08) (end 5.08 5.08)))
      (symbol "Dual_2_1" (rectangle (start -5.08 -5.08) (end 5.08 5.08))))""",
        """
    (symbol "power:GND" (power) (in_bom no) (on_board yes)
      (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "GND" (at 0 -3.81 0) (effects (font (size 1.27 1.27))))
      (symbol "GND_0_1" (polyline (pts (xy 0 0) (xy 0 -1.27) (xy 1.27 -1.27) (xy 0 -2.54)
        (xy -1.27 -1.27) (xy 0 -1.27))))
      (symbol "GND_1_1" (pin power_in line (at 0 0 270) (length 0) (name "" ) (number "1"))))""",
    ]
)


def _part(
    lib: str,
    ref: str,
    value: str,
    x: float,
    y: float,
    rot: int = 0,
    mirror: Optional[str] = None,
    unit: int = 1,
    effects: str = FONT,
    value_effects: Optional[str] = None,
    value_extra: str = "",
) -> str:
    """A placed part whose two names still lie on its centre."""
    turned = f" (mirror {mirror})" if mirror else ""
    return f"""
  (symbol (lib_id "{lib}") (at {x} {y} {rot}){turned} (unit {unit})
    (in_bom yes) (on_board yes) (dnp no)
    (uuid "11111111-0000-0000-0000-{abs(hash((ref, unit))) % 10**12:012d}")
    (property "Reference" "{ref}" (at {x} {y} 0) {effects})
    (property "Value" "{value}" (at {x} {y} 0) {value_extra}{value_effects or effects}))"""


def _ground(n: int, x: float, y: float) -> str:
    return f"""
  (symbol (lib_id "power:GND") (at {x} {y} 0) (unit 1) (in_bom no) (on_board yes) (dnp no)
    (uuid "22222222-0000-0000-0000-{n:012d}")
    (property "Reference" "#PWR{n:02d}" (at {x} {y + 6.35} 0)
      (effects (font (size 1.27 1.27)) (hide yes)))
    (property "Value" "GND" (at {x} {y + 3.81} 0) {FONT}))"""


def _wire(*points: tuple) -> str:
    return "".join(
        f"\n  (wire (pts (xy {a[0]} {a[1]}) (xy {b[0]} {b[1]})) (stroke (width 0) (type default)))"
        for a, b in zip(points, points[1:])
    )


def _sheet(tmp_path: Path, *items: str) -> Path:
    path = tmp_path / "s.kicad_sch"
    path.write_text(
        '(kicad_sch (version 20250114) (generator "test")\n'
        '  (uuid "aaaaaaaa-0000-0000-0000-0000000005a1") (paper "A4")\n'
        f"  (lib_symbols {LIBS})"
        + "".join(items)
        + '\n  (sheet_instances (path "/" (page "1"))))\n',
        encoding="utf-8",
    )
    return path


def _place(path: Path, **extra: Any) -> Dict[str, Any]:
    result = SchematicFieldLayoutCommands().autoplace_schematic_fields(
        {"schematicPath": str(path), **extra}
    )
    assert result["success"] is True, result
    return result


def _problems(path: Path) -> List[Any]:
    return check_legibility(path)["problems"]


def _boxes(path: Path, ref: str) -> List[Any]:
    return [t.box for t in collect(path).texts if t.owner == ref]


def _gap(a: Any, b: Any) -> float:
    return max(a[0] - b[2], b[0] - a[2], a[1] - b[3], b[1] - a[3])


def test_a_row_of_pull_ups_under_a_supply_line(tmp_path: Path) -> None:
    items = [_wire((60.96, 81.28), (142.24, 81.28))]
    for i, x in enumerate((76.2, 86.36, 96.52, 106.68)):
        items.append(_part("T:R", f"R{i + 1}", "4.7k", x, 88.9))
        items.append(_wire((x, 81.28), (x, 85.09)))
        items.append(_wire((x, 92.71), (x, 101.6 + 2.54 * i), (142.24, 101.6 + 2.54 * i)))
    path = _sheet(tmp_path, *items)
    result = _place(path)
    assert _problems(path) == []
    assert result["updated_count"] == 8
    assert "crowded" not in result


def test_names_of_a_part_lying_in_a_wire_are_beside_the_wire(tmp_path: Path) -> None:
    path = _sheet(
        tmp_path,
        _part("T:R", "R5", "330", 101.6, 101.6, rot=90),
        _wire((80, 101.6), (97.79, 101.6)),
        _wire((105.41, 101.6), (130, 101.6)),
    )
    _place(path)
    assert _problems(path) == []


def test_an_ic_with_its_capacitor_and_ground_symbols(tmp_path: Path) -> None:
    path = _sheet(
        tmp_path,
        _part("T:U", "U2", "ATtiny85-20S", 127, 101.6, effects=LEFT),
        _part("T:C", "C3", "100n", 109.22, 99.06, effects=LEFT),
        _wire((96.52, 81.28), (109.22, 81.28), (127, 81.28), (160, 81.28)),
        _wire((127, 81.28), (127, 88.9)),
        _wire((109.22, 81.28), (109.22, 95.25)),
        _wire((109.22, 102.87), (109.22, 119.38)),
        _wire((127, 114.3), (127, 119.38)),
        _ground(1, 109.22, 119.38),
        _ground(2, 127, 119.38),
    )
    _place(path)
    assert _problems(path) == []


@pytest.mark.parametrize("lib", ["T:R", "T:C"])
@pytest.mark.parametrize("mirror", [None, "x", "y"])
@pytest.mark.parametrize("rot", [0, 90, 180, 270])
def test_names_stand_next_to_the_part_whichever_way_it_is_turned(
    tmp_path: Path, rot: int, mirror: Optional[str], lib: str
) -> None:
    effects = LEFT if lib == "T:C" else FONT
    path = _sheet(tmp_path, _part(lib, "X1", "100n", 101.6, 101.6, rot, mirror, effects=effects))
    _place(path)
    (body,) = [b[3] for b in collect(path).bodies]
    reference, value = _boxes(path, "X1")
    for box in (reference, value):
        assert not overlap(box, body)
        assert _gap(box, body) <= 4.0
        assert box[2] - box[0] > box[3] - box[1] or len("X1") == 2  # reads left to right
    assert reference[1] < value[1]  # the reference is the upper one


def test_hidden_names_stay_hidden_and_where_they_are(tmp_path: Path) -> None:
    hidden = "(effects (font (size 1.27 1.27)) (hide yes))"
    path = _sheet(tmp_path, _part("T:R", "R1", "10k", 101.6, 101.6, value_effects=hidden))
    result = _place(path)
    text = path.read_text(encoding="utf-8")
    assert re.search(r'"Value" "10k" \(at 101\.6 101\.6 0\) \(effects .*\(hide yes\)\)', text)
    assert result["updated_count"] == 1


def test_a_name_marked_do_not_autoplace_is_left_alone(tmp_path: Path) -> None:
    path = _sheet(
        tmp_path,
        _part("T:R", "R1", "10k", 101.6, 101.6, value_extra="(do_not_autoplace yes) "),
    )
    _place(path)
    assert '"Value" "10k" (at 101.6 101.6 0)' in path.read_text(encoding="utf-8")


def test_every_unit_gets_its_names(tmp_path: Path) -> None:
    path = _sheet(
        tmp_path,
        _part("T:Dual", "U7", "LM358", 80, 101.6, unit=1),
        _part("T:Dual", "U7", "LM358", 160, 101.6, unit=2),
    )
    result = _place(path)
    assert result["updated_count"] == 4
    left, right = [b[3] for b in collect(path).bodies]
    boxes = _boxes(path, "U7")
    assert [round(min(abs(_gap(b, left)), 99)) <= 4 for b in boxes] == [True, True, False, False]
    assert [round(min(abs(_gap(b, right)), 99)) <= 4 for b in boxes] == [False, False, True, True]
    assert _problems(path) == []


def test_a_part_without_room_is_named(tmp_path: Path) -> None:
    # Wires every 1.27 mm on all sides: there is nowhere to put a name.
    grid = [_wire((60, 60 + 1.27 * i), (150, 60 + 1.27 * i)) for i in range(70)]
    path = _sheet(tmp_path, _part("T:R", "R1", "10k", 101.6, 101.6), *grid)
    result = _place(path)
    assert result["crowded"] == ["R1"]
    assert "R1" in result["message"]


def test_only_the_names_change(tmp_path: Path) -> None:
    path = _sheet(
        tmp_path,
        _part("T:C", "C1", 'a "quoted" (value'.replace('"', '\\"'), 101.6, 101.6, 90, "y"),
        _part("T:R", "R1", "10k", 127, 101.6),
        _wire((60.96, 81.28), (142.24, 81.28)),
    )
    before = path.read_text(encoding="utf-8")
    _place(path, references=["C1"])
    after = path.read_text(encoding="utf-8")

    def without_names(text: str) -> str:
        start = text.index("(uuid", text.index('(lib_id "T:C")'))
        end = text.index('(lib_id "T:R")')
        return text[:start] + text[end:]

    assert without_names(after) == without_names(before)
    assert after != before
    assert _place(path, references=["C1"])["updated_count"] == 2
    assert path.read_text(encoding="utf-8") == after  # placing twice changes nothing


def test_a_batch_places_names_the_same_way(tmp_path: Path) -> None:
    path = _sheet(tmp_path, _wire((60.96, 81.28), (142.24, 81.28)))
    result = SchematicBatchCommands(types.SimpleNamespace()).batch_add_components(
        {
            "schematicPath": str(path),
            "components": [
                {"symbol": "T:C", "reference": "C1", "value": "100n", "position": {"x": x, "y": y}}
                | {"reference": ref}
                for ref, x, y in (("C1", 76.2, 88.9), ("C2", 88.9, 88.9))
            ]
            + [{"symbol": "power:GND", "position": {"x": 76.2, "y": 92.71}}],
        }
    )
    assert result["success"] is True, result
    assert _problems(path) == []
    text = path.read_text(encoding="utf-8")
    for entry in result["added"]:
        for prop, key in (("Reference", "ref_position"), ("Value", "value_position")):
            at = entry[key]
            assert re.search(
                rf'\(property "{prop}" "[^"]*"\s*\(at {at["x"]:g} {at["y"]:g} ', text
            ), (entry["reference"], prop, at)


def test_a_batch_can_leave_the_names_to_the_library(tmp_path: Path) -> None:
    path = _sheet(tmp_path)
    SchematicBatchCommands(types.SimpleNamespace()).batch_add_components(
        {
            "schematicPath": str(path),
            "components": [
                {"symbol": "T:C", "reference": "C1", "position": {"x": 76.2, "y": 88.9}}
            ],
            "auto_position_fields": False,
        }
    )
    assert re.search(
        r'\(property "Reference" "C1"\s*\(at 76\.835 86\.36 0\)', path.read_text(encoding="utf-8")
    )


def test_a_long_name_sees_the_part_it_would_reach(tmp_path: Path) -> None:
    # Below U1 there is room for its 66 mm long value to the left only: to the
    # right it would run into U2, which begins 43 mm beyond the body.
    path = _sheet(
        tmp_path,
        _part("T:U", "U1", "W" * 55, 160.02, 101.6),
        _part("T:U", "U2", "x", 223.52, 113.03),
    )
    _place(path)
    assert _problems(path) == []


def test_a_value_taken_from_another_field_gets_the_room_it_is_drawn_with(tmp_path: Path) -> None:
    path = _sheet(tmp_path, _part("T:R", "R1", "${Rating}", 101.6, 101.6))
    text = path.read_text(encoding="utf-8")
    rating = f'(property "RATING" "{"W" * 20}" (at 0 0 0) (effects (hide yes)))'
    path.write_text(text.replace('(property "Value" "${', rating + ' (property "Value" "${'))
    wall = _wire((116.84, 88.9), (116.84, 114.3))  # 14 mm right of R1; the value needs 24
    path.write_text(path.read_text().replace("\n  (sheet_instances", wall + "\n  (sheet_instances"))
    _place(path)
    (value_at,) = re.findall(r'"\$\{Rating\}" \(at (\S+) (\S+) ', path.read_text())
    assert float(value_at[0]) < 101.6  # on the free side


def test_a_name_keeps_off_large_pin_numbers(tmp_path: Path) -> None:
    # Old libraries write pin numbers larger than KiCad does today, up into the names.
    big = "(effects (font (size 1.778 1.778)))"
    connector = f"""
    (symbol "T:J" (in_bom yes) (on_board yes)
      (property "Reference" "J" (at 0 5.08 0) {FONT})
      (property "Value" "J" (at 0 -5.08 0) {FONT})
      (symbol "J_1_1" (rectangle (start 0 1.27) (end 5.08 -10.16))
        (pin passive line (at 7.62 0 180) (length 2.54) (name "~" {FONT}) (number "1" {big}))
        (pin passive line (at 7.62 -5.08 180) (length 2.54) (name "~" {FONT}) (number "2" {big}))
        (pin passive line (at 7.62 -7.62 180) (length 2.54) (name "~" {FONT}) (number "3" {big}))))"""
    path = _sheet(tmp_path, _part("T:J", "J5", "a long connector name", 101.6, 101.6))
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("(lib_symbols ", "(lib_symbols " + connector), encoding="utf-8")
    _place(path)
    number_1 = (107.3, 101.6 - 0.3 - 1.2 * 1.778, 108.6, 101.3)  # over the middle of its pin
    assert not any(overlap(box, number_1) for box in _boxes(path, "J5"))
    assert _problems(path) == []


def test_a_batch_can_mirror_a_part(tmp_path: Path) -> None:
    path = _sheet(tmp_path)
    component = {"symbol": "T:U", "reference": "U1", "position": {"x": 101.6, "y": 101.6}}
    SchematicBatchCommands(types.SimpleNamespace()).batch_add_components(
        {"schematicPath": str(path), "components": [{**component, "mirrorY": True}]}
    )
    text = path.read_text(encoding="utf-8")
    assert "(at 101.6 101.6 0) (mirror y)" in text
    pins = [line for body in collect(path).bodies for line in body[2]]
    assert min(x for line in pins for x, _ in line) == pytest.approx(101.6 - 12.7)
