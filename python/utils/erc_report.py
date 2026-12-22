"""Read the JSON report of ``kicad-cli sch erc``."""

import json
from pathlib import Path
from typing import Any, Dict, List

# KiCad 10.0.6 converts ERC positions with the board's internal units, so its JSON
# report has them 100 times too small although it says "mm" (the text report is
# right). No real position of a whole report lies this close to the sheet's top left
# corner: 12 mm is a hundredth of the longest side of an A0 sheet, and every
# drawing frame keeps 10 mm clear.
_SCALE = 100
_CORNER_MM = 12.0


def _positions(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    violations = list(report.get("violations") or [])
    for sheet in report.get("sheets") or []:
        violations.extend(sheet.get("violations") or [])
    return [
        item["pos"]
        for violation in violations
        for item in violation.get("items") or []
        if isinstance(item.get("pos"), dict)
    ]


def correct_positions(report: Dict[str, Any]) -> Dict[str, Any]:
    """Scale the positions of a report that KiCad wrote 100 times too small.

    A report with positions where parts can be is returned as it is, so a KiCad
    release that writes them correctly needs no change here.
    """
    positions = _positions(report)
    largest = max((abs(p.get(axis) or 0) for p in positions for axis in "xy"), default=0)
    if report.get("coordinate_units", "mm") != "mm" or largest >= _CORNER_MM:
        return report
    for position in positions:
        for axis in "xy":
            if position.get(axis) is not None:
                position[axis] = round(position[axis] * _SCALE, 4)
    return report


def read_erc_report(path: Path) -> Dict[str, Any]:
    """The report at *path*, with every position in sheet millimetres."""
    data: Dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    return correct_positions(data)
