"""add_schematic_wire says what the wire it drew touches.

A wire drawn straight over a pin leaves the pin unconnected (#522), and that is
how a supply line reads: one long wire with symbols hanging on it. The tool
reported success, and ERC found the open pins later. The same reply called an
end "maybe floating" when it sat on another wire and had its junction dot.
"""

import shutil
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from tests.test_junction_wire_tee import (  # noqa: E402
    SYMBOLS,
    _kicad_joins_r1_r2,
    _sch,
    _wire,
)

needs_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture()
def iface() -> Any:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        interface = KiCADInterface.__new__(KiCADInterface)
        interface.board = None
        return interface


def _draw(iface: Any, path: Path, waypoints: list, **extra: Any) -> dict:
    result = iface._handle_add_schematic_wire(
        {"schematicPath": str(path), "waypoints": waypoints, **extra}
    )
    assert result["success"] is True, result
    return result


def _write(tmp_path: Path, body: str = "", symbols: str = SYMBOLS) -> Path:
    path = tmp_path / "s.kicad_sch"
    path.write_text(_sch(body, symbols), encoding="utf-8")
    return path


# R1 pin 2 is at (101.27, 100), R2 pin 2 at (101.27, 130).


def test_a_wire_over_a_pin_names_the_pin_it_leaves_open(iface: Any, tmp_path: Path) -> None:
    path = _write(tmp_path)
    result = _draw(iface, path, [[101.27, 90], [101.27, 130]])

    assert [(p["reference"], p["pin"]) for p in result["pinsPassedOver"]] == [("R1", "2")]
    assert result["pinsPassedOver"][0]["position"] == [101.27, 100]
    (warning,) = [w for w in result["warnings"] if "middle of a wire" in w]
    assert "R1/2 at [101.27, 100" in warning
    assert "not connected" in warning
    assert "add_junction" in warning
    assert warning in result["message"]


def test_a_pin_given_as_a_waypoint_is_connected(iface: Any, tmp_path: Path) -> None:
    path = _write(tmp_path)
    result = _draw(iface, path, [[101.27, 90], [101.27, 100], [101.27, 130]])
    assert "pinsPassedOver" not in result
    assert not any("middle of a wire" in w for w in result.get("warnings", []))


@needs_kicad
def test_kicad_agrees_on_both(iface: Any, tmp_path: Path) -> None:
    over, through = tmp_path / "over", tmp_path / "through"
    over.mkdir()
    through.mkdir()
    a, b = _write(over), _write(through)
    _draw(iface, a, [[101.27, 90], [101.27, 130]])
    _draw(iface, b, [[101.27, 90], [101.27, 100], [101.27, 130]])
    assert _kicad_joins_r1_r2(a) is False
    assert _kicad_joins_r1_r2(b) is True


def test_only_the_new_wire_is_reported(iface: Any, tmp_path: Path) -> None:
    # The older wire already runs over R1 pin 2; the new one touches nothing.
    path = _write(tmp_path, _wire(1, 101.27, 90, 101.27, 110))
    result = _draw(iface, path, [[150, 100], [150, 130]])
    assert "pinsPassedOver" not in result


def test_snapping_off_still_reports_pins_passed_over(iface: Any, tmp_path: Path) -> None:
    path = _write(tmp_path)
    result = _draw(iface, path, [[101.27, 90], [101.27, 130]], snapToPins=False)
    assert [(p["reference"], p["pin"]) for p in result["pinsPassedOver"]] == [("R1", "2")]


@pytest.mark.parametrize(
    "end",
    [[110, 100], [120, 100]],
    ids=["middle of a wire", "end of a wire"],
)
def test_an_end_on_another_wire_is_not_called_floating(
    iface: Any, tmp_path: Path, end: list
) -> None:
    path = _write(tmp_path, _wire(1, 101.27, 100, 120, 100))
    result = _draw(iface, path, [[101.27, 130], [end[0], 130], end])
    assert "warnings" not in result, result["warnings"]
    assert result["endpoints"]["end"]["joinsWire"] is True


def test_an_end_in_empty_space_is_still_called_floating(iface: Any, tmp_path: Path) -> None:
    path = _write(tmp_path, _wire(1, 101.27, 100, 120, 100))
    result = _draw(iface, path, [[101.27, 130], [110, 130], [110, 105]])
    (warning,) = result["warnings"]
    assert "end point [110, 105]" in warning
    assert "floating" in warning
    assert "joinsWire" not in result["endpoints"]["end"]


# ---------------------------------------------------------------------------
# The other way round: a part placed with a pin on the middle of a wire.
# ---------------------------------------------------------------------------

LINE = _wire(1, 90, 101.6, 140, 101.6)  # an existing supply line


def _place(iface: Any, path: Path, x: float, y: float) -> dict:
    from commands.schematic_batch import SchematicBatchCommands

    component = {"symbol": "T:R", "reference": "R9", "position": {"x": x, "y": y}}
    return SchematicBatchCommands(iface).batch_add_components(
        {"schematicPath": str(path), "components": [component]}
    )


def test_a_part_placed_on_a_wire_names_its_open_pins(iface: Any, tmp_path: Path) -> None:
    path = _write(tmp_path, LINE, "")
    result = iface._handle_add_schematic_component(
        {
            "schematicPath": str(path),
            "component": {"library": "T", "type": "R", "reference": "R9", "x": 101.6, "y": 101.6},
        }
    )
    assert result["success"] is True, result
    assert [(p["reference"], p["pin"]) for p in result["pinsPassedOver"]] == [
        ("R9", "1"),
        ("R9", "2"),
    ]
    assert all("add_junction" in w and "not connected" in w for w in result["warnings"])


def test_a_batch_names_them_too(iface: Any, tmp_path: Path) -> None:
    result = _place(iface, _write(tmp_path, LINE, ""), 101.6, 101.6)
    assert result["success"] is True, result
    assert [(p["reference"], p["pin"]) for p in result["pinsPassedOver"]] == [
        ("R9", "1"),
        ("R9", "2"),
    ]
    assert len(result["warnings"]) == 2


def test_a_part_beside_the_wire_gets_no_warning(iface: Any, tmp_path: Path) -> None:
    result = _place(iface, _write(tmp_path, LINE, ""), 101.6, 111.76)
    assert result["success"] is True, result
    assert "pinsPassedOver" not in result
    assert "warnings" not in result


@needs_kicad
def test_the_advice_connects_the_pin(iface: Any, tmp_path: Path) -> None:
    """add_junction on the reported position joins the pin, and later edits keep it."""
    path = _write(tmp_path)
    (pin,) = _draw(iface, path, [[101.27, 90], [101.27, 130]])["pinsPassedOver"]
    x, y = pin["position"]
    done = iface._handle_add_junction({"schematicPath": str(path), "x": x, "y": y})
    assert done["success"] is True, done
    assert _kicad_joins_r1_r2(path) is True
    _draw(iface, path, [[150, 60], [160, 60]])
    assert _kicad_joins_r1_r2(path) is True


def test_place_and_connect_passes_the_warnings_on(iface: Any, tmp_path: Path) -> None:
    from commands.schematic_batch import SchematicBatchCommands

    component = {
        "symbol": "T:R",
        "reference": "R9",
        "position": {"x": 101.6, "y": 101.6},
        "nets": {"1": "SIG"},
    }
    result = SchematicBatchCommands(iface).batch_add_and_connect(
        {"schematicPath": str(_write(tmp_path, LINE, "")), "components": [component]}
    )
    assert result["added_count"] == 1, result
    assert sum("middle of a wire" in w for w in result["warnings"]) == 2
