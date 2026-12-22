"""ERC positions are where the parts are.

KiCad 10.0.6 writes the positions in its ERC JSON report 100 times too small
(0.6096 for a pin at 60.96 mm) under "coordinate_units": "mm"; its text report
has them right. run_erc and explain_erc passed the small numbers on.
"""

import json
import shutil
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands import quality_handlers  # noqa: E402

from tests.test_junction_wire_tee import SYMBOLS, _sch  # noqa: E402

needs_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="needs kicad-cli")


@pytest.fixture()
def iface() -> Any:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        interface = KiCADInterface.__new__(KiCADInterface)
        interface.design_rule_commands = MagicMock()
        interface.design_rule_commands._find_kicad_cli.return_value = "kicad-cli"
        return interface


def _report(*positions: tuple, units: str = "mm") -> dict:
    return {
        "coordinate_units": units,
        "sheets": [
            {
                "path": "/",
                "violations": [
                    {
                        "type": "pin_not_connected",
                        "severity": "error",
                        "description": "Pin not connected",
                        "items": [{"description": "a pin", "pos": {"x": x, "y": y}}],
                    }
                    for x, y in positions
                ],
            }
        ],
    }


def _writes(report: dict) -> Any:
    def run(cmd: list, **_: Any) -> Any:
        Path(cmd[cmd.index("--output") + 1]).write_text(json.dumps(report), encoding="utf-8")
        return MagicMock(returncode=0, stderr="", stdout="")

    return run


def _run_erc(iface: Any, tmp_path: Path, report: dict) -> list:
    sch = tmp_path / "s.kicad_sch"
    sch.write_text("(kicad_sch)", encoding="utf-8")
    with patch("subprocess.run", side_effect=_writes(report)):
        result = iface._handle_run_erc({"schematicPath": str(sch)})
    assert result["success"] is True, result
    return [(v["location"]["x"], v["location"]["y"]) for v in result["violations"]]


SMALL = ((0.6096, 0.8128), (2.4892, 1.1938))
RIGHT = [(60.96, 81.28), (248.92, 119.38)]


def test_run_erc_corrects_positions_that_are_100_times_too_small(
    iface: Any, tmp_path: Path
) -> None:
    assert _run_erc(iface, tmp_path, _report(*SMALL)) == RIGHT


def test_run_erc_keeps_positions_that_are_right(iface: Any, tmp_path: Path) -> None:
    assert _run_erc(iface, tmp_path, _report(*RIGHT)) == RIGHT


def test_a_report_in_other_units_is_left_alone(iface: Any, tmp_path: Path) -> None:
    assert _run_erc(iface, tmp_path, _report((2.4, 3.2), units="in")) == [(2.4, 3.2)]


def test_explain_erc_corrects_them_too(tmp_path: Path) -> None:
    sch = tmp_path / "s.kicad_sch"
    sch.write_text("(kicad_sch)", encoding="utf-8")

    def run_cli(args: list, *_: Any, **__: Any) -> dict:
        _writes(_report(*SMALL))(["kicad-cli", *args])
        return {"returncode": 0, "stderr": ""}

    with patch.object(quality_handlers, "_run_cli", side_effect=run_cli):
        run = quality_handlers._run_erc_report(sch)
    violations = run["report"]["sheets"][0]["violations"]
    assert [(v["items"][0]["pos"]["x"], v["items"][0]["pos"]["y"]) for v in violations] == RIGHT


@needs_kicad
def test_kicads_own_report_gives_the_real_place_of_an_open_pin(iface: Any, tmp_path: Path) -> None:
    # R1 pin 2 is at (101.27, 100), R2 pin 2 at (101.27, 130); nothing is wired.
    sch = tmp_path / "s.kicad_sch"
    sch.write_text(_sch("", SYMBOLS), encoding="utf-8")
    iface.design_rule_commands._find_kicad_cli.return_value = shutil.which("kicad-cli")
    result = iface._handle_run_erc({"schematicPath": str(sch)})
    places = {
        (round(v["location"]["x"], 2), round(v["location"]["y"], 2))
        for v in result["violations"]
        if v["type"] == "pin_not_connected"
    }
    assert (101.27, 100.0) in places, result["violations"]
    assert (101.27, 130.0) in places
