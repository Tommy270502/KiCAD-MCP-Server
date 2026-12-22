"""List, move and delete the no-connect marks (X) on a schematic sheet.

``add_no_connect`` places one. A mark that stays behind after a pin came into use,
or after its symbol was redrawn, is an ERC error with no tool to clear it.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import sexpdata
from commands.schematic_analysis import (
    _compute_pin_positions_direct,
    _extract_lib_symbols,
    _parse_symbols,
    _to_iu,
)
from commands.schematic_rectangles import _child_spans, _delete_span, _fmt, _load, _point
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.sexpr_format import iter_child_offsets, match_paren
from utils.sheet_model import Sheet

logger = logging.getLogger("kicad_interface")

_POINT_SHAPES = '[x, y] or {"x": .., "y": ..}'
Mark = Tuple[int, int, Dict[str, Any]]


class _Refused(Exception):
    """A request that cannot be carried out; its text goes to the caller."""


def _pins(sheet: list) -> Dict[Tuple[int, int], str]:
    """Position (KiCad's internal units) of every pin end on the sheet -> "U1/4"."""
    libs = _extract_lib_symbols(sheet)
    ends: Dict[Tuple[int, int], str] = {}
    for sym in _parse_symbols(sheet):
        if not sym["reference"] or sym["reference"].startswith("_TEMPLATE"):
            continue
        defs = {
            num: pin
            for num, pin in libs.get(sym["lib_id"], {}).get("pins", {}).items()
            if pin.get("unit", 0) in (0, sym["unit"])
        }
        for number, (x, y) in _compute_pin_positions_direct(sym, defs).items():
            ends.setdefault(_to_iu(x, y), f"{sym['reference']}/{number}")
    return ends


def _marks(content: str) -> List[Mark]:
    """(start, end inclusive, description) of each no-connect mark on the sheet."""
    pins = _pins(sexpdata.loads(content))
    found = []
    for start in iter_child_offsets(content, depth=2):
        if not re.match(r"\(no_connect[\s)]", content[start : start + 12]):
            continue
        end = match_paren(content, start)
        node = {str(c[0]): c for c in sexpdata.loads(content[start : end + 1])[1:]}
        x, y = float(node["at"][1]), float(node["at"][2])
        found.append(
            (
                start,
                end,
                {
                    "uuid": str(node["uuid"][1]) if "uuid" in node else "",
                    "position": {"x": round(x, 4), "y": round(y, 4)},
                    "pin": pins.get(_to_iu(x, y)),
                },
            )
        )
    return found


def _pin_position(content: str, reference: str, pin: Any) -> Tuple[float, float]:
    name = f"{reference}/{pin}"
    for (x, y), found in _pins(sexpdata.loads(content)).items():
        if found == name:
            return x / 10000, y / 10000
    raise _Refused(f"No pin {pin} on {reference} on this sheet")


def _place(content: str, params: Dict[str, Any], prefix: str = "") -> Optional[Tuple[float, float]]:
    """The point named by position or componentRef + pinNumber, or None if neither is given."""

    def name(key: str) -> str:
        return prefix + key[0].upper() + key[1:] if prefix else key

    position, ref, pin = (params.get(name(k)) for k in ("position", "componentRef", "pinNumber"))
    if position is not None:
        point = _point(position)
        if point is None:
            raise _Refused(f"{name('position')} must be {_POINT_SHAPES}")
        return point[0], point[1]
    if ref is None and pin is None:
        return None
    if ref is None or pin is None:
        raise _Refused(f"{name('componentRef')} and {name('pinNumber')} go together")
    return _pin_position(content, str(ref), pin)


def _find(content: str, params: Dict[str, Any]) -> Tuple[Mark, List[Mark]]:
    marks = _marks(content)
    uid = params.get("uuid")
    if uid is not None:
        hit = next((m for m in marks if m[2]["uuid"] == uid), None)
        wanted = f"uuid {uid}"
    else:
        point = _place(content, params)
        if point is None:
            raise _Refused("Name the mark by uuid, position, or componentRef + pinNumber")
        iu = _to_iu(*point)
        hit = next(
            (m for m in marks if _to_iu(m[2]["position"]["x"], m[2]["position"]["y"]) == iu), None
        )
        wanted = f"({_fmt(point[0])}, {_fmt(point[1])})"
    if hit is None:
        here = "; ".join(_label(m[2]) for m in marks) or "none"
        raise _Refused(f"No no-connect mark at {wanted}. Marks on this sheet: {here}")
    return hit, marks


def _label(mark: Dict[str, Any]) -> str:
    at = mark["position"]
    pin = f" on {mark['pin']}" if mark["pin"] else " on no pin (a leftover)"
    return f"{mark['uuid']} ({_fmt(at['x'])}, {_fmt(at['y'])}){pin}"


def list_no_connects(params: Dict[str, Any]) -> Dict[str, Any]:
    """Every no-connect mark with the pin it sits on (null: a leftover on no pin)."""
    path, error = _load(params)
    if path is None:
        return error or {}
    try:
        content, _ = read_text_preserve_newline(path)
        marks = [d for _, _, d in _marks(content)]
        sheet = Sheet(content, path)
        led = {}  # marks at the end of a wire that leads to a pin
        for island in sheet.islands():
            pins = [p for p in island.pins if p.is_part or p.is_sheet_pin]
            for item in island.of("no_connect"):
                if pins:
                    led[item.at] = str(pins[0])
    except Exception as e:
        logger.error(f"Error listing no-connects: {e}")
        return {"success": False, "message": f"Failed to read the no-connect marks: {e}"}
    if not marks:
        message = f"No no-connect marks on {path.name}."
        return {"success": True, "noConnects": [], "count": 0, "message": message}
    good, strays = [], []
    for mark in marks:
        at = mark["position"]
        where = f"({_fmt(at['x'])}, {_fmt(at['y'])})"
        wire = led.get(_to_iu(at["x"], at["y"]))
        if mark["pin"]:
            good.append(f"{mark['pin']} {where}")
        elif wire:
            mark["onWireTo"] = wire
            good.append(f"wire to {wire} {where}")
        else:
            strays.append(f"{where} uuid {mark['uuid']}")
    lines = [f"{len(marks)} no-connect mark{'s' if len(marks) != 1 else ''} on {path.name}."]
    if strays:
        lines.append(
            f"{len(strays)} on no pin: leftovers of a deleted or moved part, to be deleted "
            "(ERC: no_connect_dangling). clean_schematic removes them all; delete_no_connect one:"
        )
        lines += strays
        if sheet.unknown_symbols:
            lines.append(
                "But these symbols have no definition in the file, so their pins are unknown: "
                + ", ".join(sheet.unknown_symbols)
            )
    if good:
        lines.append("On pins: " + "; ".join(good))
    return {"success": True, "noConnects": marks, "count": len(marks), "message": "\n".join(lines)}


def _save(path: Path, content: str, newline: str) -> None:
    sexpdata.loads(content)  # never write a file that no longer parses
    write_text_atomic(path, content, newline)


def delete_no_connect(params: Dict[str, Any]) -> Dict[str, Any]:
    """Delete the mark named by uuid, position or componentRef + pinNumber."""
    path, error = _load(params)
    if path is None:
        return error or {}
    try:
        content, newline = read_text_preserve_newline(path)
        (start, end, mark), _ = _find(content, params)
        start, stop = _delete_span(content, start, end)
        _save(path, content[:start] + content[stop:], newline)
    except _Refused as e:
        return {"success": False, "message": str(e)}
    except Exception as e:
        logger.error(f"Error deleting no-connect: {e}")
        return {"success": False, "message": f"Failed to delete the no-connect mark: {e}"}
    return {
        "success": True,
        "deleted": mark,
        "message": f"Deleted no-connect mark {_label(mark)}",
    }


def move_no_connect(params: Dict[str, Any]) -> Dict[str, Any]:
    """Move a mark to toPosition or to the pin toComponentRef + toPinNumber."""
    path, error = _load(params)
    if path is None:
        return error or {}
    try:
        content, newline = read_text_preserve_newline(path)
        (start, end, mark), marks = _find(content, params)
        target = _place(content, params, prefix="to")
        if target is None:
            raise _Refused("Say where to: toPosition, or toComponentRef + toPinNumber")
        for _, _, other in marks:
            at = other["position"]
            if other is not mark and _to_iu(at["x"], at["y"]) == _to_iu(*target):
                raise _Refused(f"A no-connect mark is there already: {_label(other)}")
        block = content[start : end + 1]
        s, e = _child_spans(block)["at"]
        block = f"{block[:s]}(at {_fmt(target[0])} {_fmt(target[1])}){block[e + 1 :]}"
        updated = content[:start] + block + content[end + 1 :]
        _save(path, updated, newline)
        moved = next(d for _, _, d in _marks(updated) if d["uuid"] == mark["uuid"])
    except _Refused as e:
        return {"success": False, "message": str(e)}
    except Exception as e:
        logger.error(f"Error moving no-connect: {e}")
        return {"success": False, "message": f"Failed to move the no-connect mark: {e}"}
    return {
        "success": True,
        "noConnect": moved,
        "message": f"Moved no-connect mark to {_label(moved)}",
    }
