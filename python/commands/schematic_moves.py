"""move_schematic_component: move one or several parts and keep the netlist."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

from commands.schematic_cleanup import schematic_file
from utils.netlist_proof import Proof, prove, root_of, write_all
from utils.sheet_model import GRID, Edits, Item, Point, Sheet, iu, mm, show
from utils.sheet_moves import Blocked, Mover, same_connections

logger = logging.getLogger("kicad_interface")

_EXAMPLE = (
    'moves: [{"reference": "C1", "position": [101.6, 50.8]}, {"reference": "R2", "by": [0, 10.16]}]'
)


def pair(value: Any) -> Optional[Point]:
    """[x, y] or {x, y} in mm, as internal units."""
    if isinstance(value, dict):
        value = [value.get("x"), value.get("y")]
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        return iu(value[0]), iu(value[1])
    except (TypeError, ValueError):
        return None


def _refused(message: str) -> Dict[str, Any]:
    return {"success": False, "message": message}


def _requested(sheet: Sheet, moves: List[Dict[str, Any]]) -> Tuple[Dict[Item, Point], List[str]]:
    """The shift of every symbol to move, and what is wrong with the request."""
    shifts: Dict[Item, Point] = {}
    problems: List[str] = []
    for move in moves:
        reference = str(move.get("reference") or "")
        unit = move.get("unit")
        placed = [s for s in sheet.symbols if s.name == reference]
        if not placed:
            here = sorted({s.name for s in sheet.parts})
            problems.append(
                f"Component {reference or '(no reference)'} not found on this sheet. "
                f"Parts here: {', '.join(here[:40]) or 'none'}"
            )
            continue
        chosen = [s for s in placed if unit is None or s.unit == int(unit)]
        if not chosen:
            units = ", ".join(str(u) for u in sorted({s.unit for s in placed}))
            problems.append(f"Component {reference} has no unit {unit}; units placed here: {units}")
            continue
        target, by = pair(move.get("position")), pair(move.get("by"))
        if (target is None) == (by is None):
            problems.append(
                f"{reference}: give either position or by, as [x, y] in mm, e.g. {_EXAMPLE}"
            )
            continue
        if target is not None:
            chosen = chosen[:1]  # one position names one placement
            by = target[0] - chosen[0].at[0], target[1] - chosen[0].at[1]
        for symbol in chosen:
            if symbol in shifts:
                problems.append(f"{reference} is named twice")
            shifts[symbol] = by or (0, 0)
    return shifts, problems


def move_symbols(params: Dict[str, Any]) -> Dict[str, Any]:
    """Move parts; with preserveWires (default) every connection stays."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    moves = params.get("moves")
    if not moves:
        if not params.get("reference"):
            return _refused(f"schematicPath and reference (or moves) are required, e.g. {_EXAMPLE}")
        moves = [{k: params.get(k) for k in ("reference", "position", "by", "unit")}]
        if pair(moves[0]["position"]) is None and pair(moves[0]["by"]) is None:
            return _refused("position with x and y is required, as [x, y] or {x, y} in mm")
    if not isinstance(moves, list) or not all(isinstance(m, dict) for m in moves):
        return _refused(f"moves must be a list, e.g. {_EXAMPLE}")
    sheet = Sheet.load(path)
    shifts, problems = _requested(sheet, moves)
    if problems:
        return _refused("Nothing was moved. " + "; ".join(problems))
    keep = params.get("preserveWires", True)
    dry_run = bool(params.get("dryRun", False))
    first = next(iter(shifts))
    counts: Dict[str, int] = {}
    lines: List[str] = []
    proof: Optional[Proof] = None
    if keep:
        try:
            result = Mover(sheet, shifts).plan()
        except Blocked as e:
            return _refused(f"Nothing was moved: {e}.")
        text = result.text
        if not same_connections(sheet, Sheet(text)):
            return _refused(
                "Nothing was moved: the wires could not be laid without changing a connection. "
                "Choose a position with more free space."
            )
        proof = prove(root_of(path), {path: text})
        if proof.same is False:
            return _refused(f"Nothing was moved. {proof.line}")
        counts = {
            "wiresMoved": result.moved_wires + result.rerouted,
            "wiresSynthesized": result.added,
            "labelsMoved": result.labels,
            "noConnectsMoved": result.marks,
        }
        if result.moved_wires or result.rerouted or result.added:
            lines.append(
                f"Wires: {result.moved_wires} moved along, {result.rerouted} laid again, "
                f"{result.added} added."
            )
        if result.power:
            lines.append("Moved along: " + ", ".join(result.power))
        lines += [f"note: {n}" for n in result.notes]
    else:
        edits = Edits(sheet)
        for symbol, by in shifts.items():
            edits.shift(symbol, *by)
        text = edits.apply()
        lines.append(
            "Wires were left where they are (preserveWires: false); check the connections."
        )
    off_grid = sorted(
        {
            p.owner.name
            for s, by in shifts.items()
            for p in s.pins
            if (p.at[0] + by[0]) % GRID or (p.at[1] + by[1]) % GRID
        }
    )
    if off_grid:
        lines.append(f"note: pins off the 1.27 mm grid: {', '.join(off_grid)}")
    if not dry_run:
        write_all({path: (text, sheet.newline)})

    def spot(symbol: Item) -> str:
        by = shifts[symbol]
        unit = f" unit {symbol.unit}" if sum(s.name == symbol.name for s in shifts) > 1 else ""
        new = (symbol.at[0] + by[0], symbol.at[1] + by[1])
        return f"{symbol.name}{unit} {show(symbol.at)} -> {show(new)}"

    head = ("Would move " if dry_run else "Moved ") + "; ".join(spot(s) for s in shifts) + "."
    if proof is not None:
        head += f" {proof.line}"
    by = shifts[first]
    return {
        "success": True,
        "oldPosition": {"x": float(mm(first.at[0])), "y": float(mm(first.at[1]))},
        "newPosition": {
            "x": float(mm(first.at[0] + by[0])),
            "y": float(mm(first.at[1] + by[1])),
        },
        "unit": params.get("unit"),
        "wiresMoved": 0,
        "wiresRemoved": 0,
        "wiresSynthesized": 0,
        "labelsMoved": 0,
        "noConnectsMoved": 0,
        "wiresStraightened": 0,
        "wiresLeftDiagonal": 0,
        **counts,
        "message": "\n".join([head, *lines]),
    }
