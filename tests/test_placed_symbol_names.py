"""A placed symbol's Reference and Value sit where the library drew them.

A symbol library counts y upwards and a sheet counts it downwards. Placement
copied the library's offset unchanged, so GND's name was printed above the
ground symbol, over the wire, and +3V3's name below its arrow.
"""

import re
import sys
from pathlib import Path
from typing import Tuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.dynamic_symbol_loader import DynamicSymbolLoader  # noqa: E402

pytestmark = pytest.mark.unit

FONT = "(effects (font (size 1.27 1.27)))"
SCH = f"""(kicad_sch (version 20250114) (generator "test")
  (uuid "aaaaaaaa-0000-0000-0000-0000000005a1")
  (paper "A4")
  (lib_symbols
    (symbol "power:GND" (power) (in_bom no) (on_board yes)
      (property "Reference" "#PWR" (at 0 -6.35 0) (effects (font (size 1.27 1.27)) (hide yes)))
      (property "Value" "GND" (at 0 -3.81 0) {FONT})
      (symbol "GND_1_1"
        (pin power_in line (at 0 0 270) (length 0) (name "GND" {FONT}) (number "1" {FONT}))
      )
    )
    (symbol "Device:C" (in_bom yes) (on_board yes)
      (property "Reference" "C" (at 0.635 2.54 0) {FONT})
      (property "Value" "C" (at 0.635 -2.54 0) {FONT})
      (symbol "C_1_1"
        (pin passive line (at 0 3.81 270) (length 2.794) (name "~" {FONT}) (number "1" {FONT}))
        (pin passive line (at 0 -3.81 90) (length 2.794) (name "~" {FONT}) (number "2" {FONT}))
      )
    )
    (symbol "Device:Bare" (in_bom yes) (on_board yes)
      (symbol "Bare_1_1"
        (pin passive line (at 0 0 270) (length 0) (name "~" {FONT}) (number "1" {FONT}))
      )
    )
  )
  (sheet_instances (path "/" (page "1")))
)
"""
X, Y = 50.8, 50.8


def _placed(tmp_path: Path, library: str, name: str, angle: float) -> dict:
    path = tmp_path / "s.kicad_sch"
    path.write_text(SCH, encoding="utf-8")
    DynamicSymbolLoader().create_component_instance(
        path, library, name, "X1", value=name, x=X, y=Y, angle=angle
    )
    block = path.read_text(encoding="utf-8").split(f'(lib_id "{library}:{name}")')[1]

    def offset(prop: str) -> Tuple[float, float]:
        m = re.search(rf'\(property "{prop}" "[^"]*"\s*\(at (\S+) (\S+) \S+\)', block)
        assert m, prop
        return round(float(m[1]) - X, 3), round(float(m[2]) - Y, 3)

    return {"Reference": offset("Reference"), "Value": offset("Value")}


# A sheet's y grows downwards: +3.81 is below the pin, -3.81 above it.
@pytest.mark.parametrize(
    "angle, value",
    [(0, (0, 3.81)), (90, (3.81, 0)), (180, (0, -3.81)), (270, (-3.81, 0))],
)
def test_the_name_of_a_ground_symbol_stays_on_the_side_of_its_drawing(
    tmp_path: Path, angle: float, value: Tuple[float, float]
) -> None:
    assert _placed(tmp_path, "power", "GND", angle)["Value"] == value


def test_a_part_keeps_its_reference_above_its_value(tmp_path: Path) -> None:
    names = _placed(tmp_path, "Device", "C", 0)
    assert names == {"Reference": (0.635, -2.54), "Value": (0.635, 2.54)}


def test_the_default_offsets_of_a_symbol_without_fields_are_unchanged(tmp_path: Path) -> None:
    names = _placed(tmp_path, "Device", "Bare", 0)
    assert names == {"Reference": (2.032, 0), "Value": (0, 2.54)}
