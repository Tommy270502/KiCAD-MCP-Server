"""run_erc names the pins it complains about, leaves none out, and checks the project.

The reply was cut at 30 violations and dropped KiCad's item descriptions, so an
open pin was "Pin not connected @ (x, y)". A sub-sheet was checked alone, which
reports its hierarchical labels as errors.
"""

import json
import sys
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from utils.erc_groups import describe_item, group_violations, pin_of  # noqa: E402

pytestmark = pytest.mark.unit


def _item(text: str, x: float = 1.0, y: float = 2.0) -> dict:
    return {"description": text, "pos": {"x": x, "y": y}}


def _violation(kind: str, message: str, *items: dict, severity: str = "error") -> dict:
    return {"type": kind, "severity": severity, "description": message, "items": list(items)}


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Symbol U1 Pin 27 [IO0, Bidirectional, Line]", ("U1", "27", "IO0")),
        ("Symbol R1 Pin 2 [Passive, Line]", ("R1", "2", "")),
        ("Symbol U1 Pin 5 [PA1, ADC, Bidirectional, Line]", ("U1", "5", "PA1, ADC")),
        ("Symbol U1 Hidden pin 9 [VCC, Power input, Line]", ("U1", "9", "VCC")),
        ("Symbol U1 [CHIP]", None),
        ("Horizontal Wire, length 2.54 mm", None),
        ("", None),
    ],
)
def test_reads_kicads_pin_text(text: str, expected: Any) -> None:
    assert pin_of(text) == expected


def test_an_item_that_is_no_pin_keeps_its_text_and_place() -> None:
    assert describe_item(_item("No Connect", 50.8, 97.79)) == "No Connect (50.8, 97.79)"


def test_groups_are_complete_and_short() -> None:
    open_pins = [
        _violation(
            "pin_not_connected",
            "Pin not connected",
            _item(f"Symbol U1 Pin {n} [IO{n}, Bidirectional, Line]"),
        )
        for n in range(1, 41)
    ]
    single = _violation(
        "pin_not_connected", "Pin not connected", _item("Symbol R1 Pin 2 [Passive, Line]")
    )
    clash = _violation(
        "pin_to_pin",
        "Pins of type Output and Power output are connected",
        _item("Symbol U1 Pin 1 [A, Output, Line]"),
        _item("Symbol U2 Pin 3 [B, Power output, Line]"),
    )
    grid = _violation(
        "endpoint_off_grid", "Off grid", _item("Vertical Wire", 5, 6), severity="warning"
    )
    groups = group_violations([("/", [grid, *open_pins, single]), ("/Power/", [clash])])

    assert [(g["type"], g["severity"], g["sheet"], g["count"]) for g in groups] == [
        ("pin_not_connected", "error", "/", 41),
        ("pin_to_pin", "error", "/Power/", 1),
        ("endpoint_off_grid", "warning", "/", 1),
    ]
    assert groups[0]["where"] == ["U1: " + ", ".join(f"{n} IO{n}" for n in range(1, 41)), "R1.2"]
    assert groups[0]["message"] == "", "the type already says it"
    assert groups[1]["where"] == ["U1.1 A + U2.3 B"]
    assert groups[2]["where"] == ["Vertical Wire (5, 6)"]


def _project(tmp_path: Path) -> Path:
    (tmp_path / "demo.kicad_pro").write_text("{}")
    (tmp_path / "demo.kicad_sch").write_text(
        '(kicad_sch (version 20250114) (generator "test") (uuid "r") (paper "A4")'
        ' (sheet (at 0 0) (size 10 10) (uuid "b") (property "Sheetname" "Power" (at 0 0 0))'
        ' (property "Sheetfile" "power.kicad_sch" (at 0 0 0)))'
        ' (sheet_instances (path "/" (page "1"))))'
    )
    sub = tmp_path / "power.kicad_sch"
    sub.write_text(
        '(kicad_sch (version 20250114) (generator "test") (uuid "s") (paper "A4")'
        ' (hierarchical_label "VIN" (shape input) (at 25.4 25.4 0)'
        ' (effects (font (size 1.27 1.27))) (uuid "h")))'
    )
    return sub


def _run(sub: Path, **params: Any) -> tuple:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        iface = KiCADInterface.__new__(KiCADInterface)
    iface.design_rule_commands = MagicMock()
    iface.design_rule_commands._find_kicad_cli.return_value = "/usr/bin/kicad-cli"
    commands: List[list] = []

    def fake(cmd: list, **_kwargs: Any) -> Any:
        commands.append(cmd)
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps({"sheets": []}))
        return MagicMock(returncode=0, stderr="")

    with patch("subprocess.run", side_effect=fake):
        result = iface._handle_run_erc({"schematicPath": str(sub), **params})
    return result, commands[0][-1]


def test_a_sub_sheet_is_checked_from_the_root(tmp_path: Path) -> None:
    sub = _project(tmp_path)
    result, checked = _run(sub)
    assert Path(checked).name == "demo.kicad_sch"
    assert result["isSubSheet"] is True and Path(result["checkedFile"]).name == "demo.kicad_sch"


def test_sheet_only_checks_the_given_file(tmp_path: Path) -> None:
    sub = _project(tmp_path)
    result, checked = _run(sub, sheetOnly=True)
    assert Path(checked) == sub
    assert result["isSubSheet"] is False
