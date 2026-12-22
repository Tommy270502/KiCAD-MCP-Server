"""Sheet blocks on the parent sheet: their frame, their pins, and new sub-sheets.

Everything lands on the 1.27 mm grid and pins sit exactly on an edge of the block. A
block with edges between grid points gives an ``endpoint_off_grid`` warning per wire.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from commands.schematic_cleanup import schematic_file
from commands.schematic_moves import pair
from commands.schematic_paper import _find_child
from commands.schematic_title_block import _read, _written
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.netlist_proof import prove, root_of, write_all
from utils.sexpr_format import QUOTED_VALUE, escape_sexpr_string
from utils.sheet_model import (
    GRID,
    Box,
    Edits,
    Item,
    Pin,
    Point,
    Sheet,
    children,
    head,
    iu,
    mm,
    on_segment,
    shifted,
    show,
    snap,
)
from utils.sheet_moves import Blocked, Mover, boxes_overlap, same_connections

logger = logging.getLogger("kicad_interface")

SIDES = {"right": 0, "top": 90, "left": 180, "bottom": 270}
_SIDE_OF = {angle: side for side, angle in SIDES.items()}
_OUT = {"right": (1, 0), "top": (0, -1), "left": (-1, 0), "bottom": (0, 1)}
_PITCH = 2 * GRID
_LETTER = 11500  # rough width of a pin name's letter


def snapped_frame(position: Any, size: Any) -> Tuple[Point, Point]:
    """(top left corner, width and height) of a new block, on the grid."""
    if isinstance(size, dict):
        size = [size.get("width", 80), size.get("height", 50)]
    x, y = pair(position) or (iu(50), iu(50))
    w, h = pair(size) or (iu(80), iu(50))
    return (snap(x), snap(y)), (max(snap(w), _PITCH), max(snap(h), _PITCH))


def side_of(pin: Pin) -> str:
    return next(side for side, out in _OUT.items() if out == pin.out)


def pin_block(name: str, kind: str, at: Point, side: str) -> str:
    from commands.wire_manager import _make_sheet_pin_text

    text = _make_sheet_pin_text(name, kind, [0, 0], SIDES[side])
    return text.replace("(at 0 0 ", f"(at {mm(at[0])} {mm(at[1])} ").strip()


def block_text(
    item: Item,
    box: Optional[Box] = None,
    pins: Optional[Dict[Pin, Optional[Tuple[Point, str]]]] = None,
    added: Tuple[str, ...] = (),
    name: Optional[str] = None,
    file: Optional[str] = None,
) -> str:
    """A sheet block with another frame, and pins moved, retyped, deleted (None) or added.

    *pins*: {pin: (new position, type)}. The name follows the top left corner and the file
    name the bottom left one.
    """
    old = item.box or (0, 0, 0, 0)
    new = box or old
    dx, top, bottom = new[0] - old[0], new[1] - old[1], new[3] - old[3]
    text = item.text
    out: List[str] = []
    at = number = 0
    for s, e in children(text):
        child = text[s:e]
        kind = head(child)
        fresh: Optional[str] = child
        if kind == "at":
            fresh = f"(at {mm(new[0])} {mm(new[1])})"
        elif kind == "size":
            fresh = f"(size {mm(new[2] - new[0])} {mm(new[3] - new[1])})"
        elif kind == "property":
            is_file = bool(re.match(r'\(property\s+"Sheet ?file"', child))
            is_name = bool(re.match(r'\(property\s+"Sheet ?name"', child))
            fresh = shifted(child, dx, bottom if is_file else top)
            value = name if is_name else file if is_file else None
            if value is not None:
                quoted = escape_sexpr_string(value)
                fresh = re.sub(
                    rf'^(\(property\s+"[^"]*"\s+){QUOTED_VALUE}',
                    lambda m: f'{m.group(1)}"{quoted}"',
                    fresh,
                    count=1,
                )
        elif kind == "pin" and number < len(item.pins):
            pin = item.pins[number]
            number += 1
            if pins and pin in pins:
                change = pins[pin]
                if change is None:
                    fresh = None
                else:
                    (x, y), etype = change
                    fresh = shifted(child, x - pin.at[0], y - pin.at[1])
                    fresh = re.sub(
                        rf"^(\(pin\s+{QUOTED_VALUE}\s+)\w+", lambda m: m.group(1) + etype, fresh
                    )
        before = text[at:s]
        out.append(before.rstrip() if fresh is None else before)
        out.append(fresh or "")
        at = e
    body = "".join(out)
    tail = text[at:]
    if added:
        body += "".join(f"\n\t\t{block}" for block in added)
        if not tail.startswith("\n"):
            tail = "\n\t" + tail.lstrip()
    return body + tail


def find_block(sheet: Sheet, name: Any) -> Tuple[Optional[Item], str]:
    """The block called *name*, or whose file is *name*; else why not."""
    wanted = str(name or "").lstrip("/")
    found = [b for b in sheet.blocks if b.name == wanted]
    found = found or [b for b in sheet.blocks if wanted and Path(b.file).name == Path(wanted).name]
    if len(found) == 1:
        return found[0], ""
    here = ", ".join(f'"{b.name}"' for b in sheet.blocks) or "none"
    if found:
        return None, f'{len(found)} sheet blocks match "{wanted}"; rename one first'
    return None, f'Sheet block "{wanted}" not found on this sheet. Blocks here: {here}'


# --------------------------------------------------------------------------- #
# Pins
# --------------------------------------------------------------------------- #


def _edge_point(box: Box, side: str, along: int) -> Point:
    x0, y0, x1, y1 = box
    return {
        "left": (x0, along),
        "right": (x1, along),
        "top": (along, y0),
        "bottom": (along, y1),
    }[side]


def _nearest_side(box: Box, p: Point) -> str:
    x0, y0, x1, y1 = box
    gaps = {
        "left": abs(p[0] - x0),
        "right": abs(p[0] - x1),
        "top": abs(p[1] - y0),
        "bottom": abs(p[1] - y1),
    }
    return min(gaps, key=lambda s: gaps[s])


def _along(box: Box, side: str, value: int) -> Optional[int]:
    """The grid position nearest to *value* strictly between the ends of the edge."""
    low, high = (box[1], box[3]) if side in ("left", "right") else (box[0], box[2])
    first = (low // GRID + 1) * GRID
    last = -(-high // GRID) * GRID - GRID
    return min(max(snap(value), first), last) if first <= last else None


def _busy(sheet: Sheet, block: Item, p: Point) -> bool:
    """A wire, pin or label is at *p* already."""
    if any(q.at == p for q in sheet.pins):
        return True
    for item in sheet.items:
        if item.kind in ("wire", "bus") and on_segment(p, item.points[0], item.points[-1]):
            return True
        if item.kind not in ("wire", "bus", "symbol", "sheet", "group") and p in item.points:
            return True
    return False


def _slots(sheet: Sheet, block: Item, box: Box, side: str, taken: Set[Point]) -> List[Point]:
    """Free places for pins on one edge, 2.54 mm apart from each other and from other pins."""
    flat = side in ("left", "right")
    low, high = (box[1], box[3]) if flat else (box[0], box[2])
    used = [p.at[1] if flat else p.at[0] for p in block.pins if side_of(p) == side]
    used += [p[1] if flat else p[0] for p in taken]
    free: List[Point] = []
    at = (low // GRID + 2) * GRID
    while at < high:
        spot = _edge_point(box, side, at)
        if all(abs(at - u) >= _PITCH for u in used) and not _busy(sheet, block, spot):
            free.append(spot)
            used.append(at)
        at += GRID
    return free


def add_pin(params: Dict[str, Any]) -> Dict[str, Any]:
    """add_sheet_pin: one pin, snapped onto the edge of the block and the grid."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    name, kind = params.get("pinName"), params.get("pinType", "bidirectional")
    if not params.get("sheetName"):
        return {"success": False, "message": "sheetName is required"}
    if not name:
        return {"success": False, "message": "pinName is required"}
    if kind not in ("input", "output", "bidirectional"):
        return {"success": False, "message": "pinType must be input, output, or bidirectional"}
    given = params.get("position")
    point = pair(given)
    if given is not None and point is None:
        return {"success": False, "message": "position must be [x, y] or {x, y} in mm"}
    sheet = Sheet.load(path)
    block, why = find_block(sheet, params["sheetName"])
    if block is None or block.box is None:
        return {"success": False, "message": why}
    if any(p.name == name for p in block.pins):
        return {"success": False, "message": f'Sheet "{block.name}" has a pin "{name}" already'}
    angle = params.get("orientation")
    if angle is not None and int(angle) % 360 not in _SIDE_OF:
        return {"success": False, "message": "orientation must be 0, 90, 180 or 270"}
    if angle is not None:
        side = _SIDE_OF[int(angle) % 360]
    elif point is not None:
        side = _nearest_side(block.box, point)
    else:
        side = "left" if kind == "input" else "right"
    if point is None:
        free = _slots(sheet, block, block.box, side, set())
        spot = free[0] if free else None
    else:
        along = _along(block.box, side, point[1] if side in ("left", "right") else point[0])
        spot = None if along is None else _edge_point(block.box, side, along)
        if spot is not None and any(p.at == spot for p in block.pins):
            free = _slots(sheet, block, block.box, side, set())
            return {
                "success": False,
                "message": f"Another pin is at {show(spot)}. Free on the {side} edge: "
                + (", ".join(show(p) for p in free[:5]) or "nothing; enlarge it with edit_sheet"),
            }
    if spot is None:
        return {
            "success": False,
            "message": f"No room on the {side} edge; enlarge the block with edit_sheet",
        }
    edits = Edits(sheet)
    edits.replace(block, block_text(block, added=(pin_block(str(name), kind, spot, side),)))
    write_text_atomic(path, edits.apply(), sheet.newline)
    message = f'Added sheet pin "{name}" ({kind}) to "{block.name}" at {show(spot)}, {side} edge.'
    if point is not None and spot != point:
        message += f" Asked for {show(point)}; pins sit on the edge and the 1.27 mm grid."
    if any(v % GRID for v in block.box):
        message += (
            f' The block is off the grid; edit_sheet with sheetName "{block.name}" repairs it.'
        )
    return {
        "success": True,
        "position": {"x": float(mm(spot[0])), "y": float(mm(spot[1]))},
        "message": message,
    }


def _labels(child: Sheet) -> Dict[str, str]:
    """{name: shape} of the hierarchical labels, top to bottom."""
    found: Dict[str, str] = {}
    for label in sorted(child.of("hierarchical_label"), key=lambda i: (i.at[1], i.at[0])):
        shape = label.shape or "bidirectional"
        if label.name not in found or found[label.name] in ("passive", "bidirectional"):
            found[label.name] = shape
    return found


def sync_sheet_pins(params: Dict[str, Any]) -> Dict[str, Any]:
    """Make the pins of sheet blocks match the hierarchical labels inside."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    sides = params.get("side") or {}
    wrong = {k: v for k, v in sides.items() if v not in SIDES}
    if wrong:
        return {"success": False, "message": f"side must be left, right, top or bottom: {wrong}"}
    sheet = Sheet.load(path)
    if params.get("sheetName"):
        block, why = find_block(sheet, params["sheetName"])
        if block is None:
            return {"success": False, "message": why}
        blocks = [block]
    else:
        blocks = sheet.blocks
    if not blocks:
        return {"success": False, "message": f"{path.name} has no sheet blocks"}
    edits = Edits(sheet)
    lines: List[str] = []
    try:
        for block in blocks:
            lines += _sync_block(sheet, block, path, sides, edits)
    except Blocked as e:
        return {"success": False, "message": f"Nothing was changed: {e}."}
    if not edits:
        return {"success": True, "message": "\n".join(["Nothing to change.", *lines])}
    text = edits.apply()
    proof = prove(root_of(path), {path: text})
    if proof.same is False:
        return {"success": False, "message": f"Nothing was changed. {proof.line}"}
    dry_run = bool(params.get("dryRun", False))
    if not dry_run:
        write_all({path: (text, sheet.newline)})
    first = ("Would change" if dry_run else "Changed") + f" sheet pins on {path.name}. {proof.line}"
    return {"success": True, "dryRun": dry_run, "message": "\n".join([first, *lines])}


def _sync_block(
    sheet: Sheet, block: Item, path: Path, sides: Dict[str, str], edits: Edits
) -> List[str]:
    file = path.parent / block.file
    where = f'"{block.name}"'
    if not block.file or not file.is_file():
        raise Blocked(f"{where} points to {block.file or 'no file'}, which does not exist")
    labels = _labels(Sheet.load(file))
    box = block.box or (0, 0, 0, 0)
    islands = {p: i for i in sheet.islands() for p in i.pins}
    lines: List[str] = []
    pins: Dict[Pin, Optional[Tuple[Point, str]]] = {}
    for pin in block.pins:
        if pin.name in labels:
            shape = labels[pin.name]
            if shape != pin.etype:
                pins[pin] = (pin.at, shape)
                lines.append(f'{where}: "{pin.name}" is now {shape} (was {pin.etype})')
            continue
        island = islands[pin]
        others = [str(p) for p in island.pins if p is not pin] + [str(i) for i in island.items]
        if others:
            alike = [n for n in labels if n.lower() == pin.name.lower()]
            hint = f'; the sheet has "{alike[0]}"' if alike else ""
            lines.append(
                f'{where}: kept "{pin.name}" at {show(pin.at)}: no such label in {block.file}'
                f"{hint}, but it is wired to {', '.join(others[:3])}"
            )
        else:
            pins[pin] = None
            lines.append(f'{where}: removed "{pin.name}": no such label in {block.file}')
    have = {p.name for p in block.pins}
    wanted: Dict[str, List[str]] = {}
    for name, shape in labels.items():
        if name not in have:
            side = sides.get(name) or ("left" if shape == "input" else "right")
            wanted.setdefault(side, []).append(name)
    blocked = [s for s in ("top", "bottom") if s in wanted]
    for side in blocked:
        if len(_slots(sheet, block, box, side, set())) < len(wanted[side]):
            raise Blocked(f"no room on the {side} edge of {where}; widen it with edit_sheet")
    bigger = box
    while any(
        len(_slots(sheet, block, bigger, s, set())) < len(names) for s, names in wanted.items()
    ):
        bigger = (bigger[0], bigger[1], bigger[2], bigger[3] + _PITCH)
        if bigger[3] - box[3] > 200 * GRID:
            raise Blocked(f"no room for the new pins on {where}")
    if bigger != box:
        if any(side_of(p) == "bottom" for p in block.pins):
            raise Blocked(f"{where} must grow, but has pins on its bottom edge; use edit_sheet")
        grown = (box[0], box[3], bigger[2], bigger[3])
        obstacle = _in_frame(sheet, block, grown)
        if obstacle:
            raise Blocked(
                f"{where} must grow down to y = {mm(bigger[3])} for its pins, but {obstacle} is "
                "there; move the block with edit_sheet first"
            )
        lines.append(
            f"{where}: enlarged to {mm(bigger[2] - bigger[0])} x {mm(bigger[3] - bigger[1])} mm"
        )
    added: List[str] = []
    for side, names in wanted.items():
        for name, spot in zip(names, _slots(sheet, block, bigger, side, set())):
            added.append(pin_block(name, labels[name], spot, side))
            lines.append(f'{where}: added "{name}" {labels[name]} at {show(spot)}, {side} edge')
    if pins or added or bigger != box:
        edits.replace(block, block_text(block, bigger, pins, tuple(added)))
    else:
        lines.append(f"{where}: {len(block.pins)} pins, {len(labels)} labels")
    longest = [
        max([len(n) for n in labels if n in names] or [0]) for names in _by_side(block, wanted)
    ]
    if sum(longest) * _LETTER + _PITCH > box[2] - box[0]:
        lines.append(f"{where}: note: the pin names may overlap; widen the block with edit_sheet")
    return lines


def _by_side(block: Item, wanted: Dict[str, List[str]]) -> List[List[str]]:
    return [
        [p.name for p in block.pins if side_of(p) == side] + wanted.get(side, [])
        for side in ("left", "right")
    ]


def _in_frame(sheet: Sheet, block: Item, box: Box, moving: Tuple[Item, ...] = ()) -> str:
    """The first thing drawn inside *box* that is not *block* itself."""
    for item in sheet.items:
        if item is block or item in moving or item.kind == "group":
            continue
        if item.box and boxes_overlap(item.box, box):
            return str(item)
        if item.kind in ("wire", "bus"):
            (ax, ay), (bx, by) = item.points[0], item.points[-1]
            if boxes_overlap((min(ax, bx), min(ay, by), max(ax, bx) + 1, max(ay, by) + 1), box):
                return str(item)
    return ""


# --------------------------------------------------------------------------- #
# The block itself
# --------------------------------------------------------------------------- #


def edit_sheet(params: Dict[str, Any], relink: Any = None) -> Dict[str, Any]:
    """Move, resize, rename or repoint a sheet block; always leaves it on the grid."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    sheet = Sheet.load(path)
    block, why = find_block(sheet, params.get("sheetName"))
    if block is None or block.box is None:
        return {"success": False, "message": why}
    given_size = params.get("size")
    if isinstance(given_size, dict):
        given_size = [given_size.get("width"), given_size.get("height")]
    position, size = pair(params.get("position")), pair(given_size)
    if params.get("position") is not None and position is None:
        return {"success": False, "message": "position must be [x, y] or {x, y} in mm"}
    if given_size is not None and (size is None or min(size) <= 0):
        return {
            "success": False,
            "message": "size must be [width, height] in mm, e.g. [50.8, 25.4]",
        }
    new_name, new_file = params.get("newName"), params.get("newFile")
    if new_name and any(b.name == new_name for b in sheet.blocks if b is not block):
        return {"success": False, "message": f'Another sheet block is called "{new_name}"'}
    file = None
    if new_file:
        target = Path(new_file) if Path(new_file).is_absolute() else path.parent / new_file
        if not target.is_file():
            return {
                "success": False,
                "message": f"{target} does not exist; newFile must name an existing .kicad_sch",
            }
        file = Path(os.path.relpath(target.resolve(), path.parent.resolve())).as_posix()

    x0, y0, x1, y1 = block.box
    left, top = (snap(position[0]), snap(position[1])) if position else (snap(x0), snap(y0))
    if size:
        width, height = snap(size[0]), snap(size[1])
    else:
        width, height = snap(x1) - snap(x0), snap(y1) - snap(y0)
    box = (left, top, left + max(width, _PITCH), top + max(height, _PITCH))
    pins: Dict[Pin, Optional[Tuple[Point, str]]] = {}
    shifts: Dict[Pin, Point] = {}
    seen: Dict[Point, Pin] = {}
    for pin in block.pins:
        side = side_of(pin)
        flat = side in ("left", "right")
        offset = snap(pin.at[1]) - snap(y0) if flat else snap(pin.at[0]) - snap(x0)
        along = (top if flat else left) + offset
        spot = _edge_point(box, side, along)
        low, high = (box[1], box[3]) if flat else (box[0], box[2])
        if not low < along < high:
            return {
                "success": False,
                "message": f'Too small: pin "{pin.name}" sits {mm(offset)} mm from the '
                f"{'top' if flat else 'left'} edge. Nothing was changed.",
            }
        if spot in seen:
            return {
                "success": False,
                "message": f'Pins "{seen[spot].name}" and "{pin.name}" would share {show(spot)}. '
                "Nothing was changed.",
            }
        seen[spot] = pin
        pins[pin] = (spot, pin.etype)
        shifts[pin] = (spot[0] - pin.at[0], spot[1] - pin.at[1])
    for item in sheet.symbols + sheet.blocks:
        if item is block or item.is_power or not item.box:
            continue
        if boxes_overlap(item.box, box) and not boxes_overlap(item.box, block.box):
            return {
                "success": False,
                "message": f"The block would cover {item}. Nothing was changed.",
            }
    drawn = block_text(block, box, pins, name=new_name)
    try:
        result = Mover(sheet, {}, shifts, {block: (drawn, box)}).plan()
    except Blocked as e:
        return {"success": False, "message": f"Nothing was changed: {e}."}
    text = result.text
    if not same_connections(sheet, Sheet(text)):
        return {
            "success": False,
            "message": "Nothing was changed: the wires at the block could not be laid without "
            "changing a connection. Choose a place with more free space.",
        }
    proof = prove(root_of(path), {path: text})
    if proof.same is False:
        return {"success": False, "message": f"Nothing was changed. {proof.line}"}
    if file:
        again = Sheet(text, path, sheet.newline)
        edits = Edits(again)
        moved = next(b for b in again.blocks if b.uuid == block.uuid)
        edits.replace(moved, block_text(moved, file=file))
        text = edits.apply()
    write_all({path: (text, sheet.newline)})
    lines = [
        f'Sheet block "{new_name or block.name}": corner {show((box[0], box[1]))}, size '
        f"{mm(box[2] - box[0])} x {mm(box[3] - box[1])} mm, on the grid. {proof.line}"
    ]
    if new_name:
        lines.append(f'Renamed from "{block.name}".')
    lines += [
        f'pin "{pin.name}" {show(pin.at)} -> {show(spot)}'
        for spot, pin in seen.items()
        if spot != pin.at
    ]
    wires = result.moved_wires + result.rerouted + result.added
    if wires:
        lines.append(f"{wires} wires followed.")
    lines += [f"note: {n}" for n in result.notes]
    if file:
        if relink is not None:
            relink(str(path), text)
        lines.append(
            f"File is now {file} (was {block.file}): the netlist follows its contents and was not "
            "compared for this change. sync_sheet_pins matches the pins."
        )
    return {"success": True, "message": "\n".join(lines)}


def copy_sheet_style(parent: Path, child: Path) -> str:
    """Give a new sheet its parent's paper, company, revision and date; what was copied."""
    source, _ = read_text_preserve_newline(parent)
    text, newline = read_text_preserve_newline(child)
    copied: List[str] = []
    paper, own = _find_child(source, "paper"), _find_child(text, "paper")
    if paper and own:
        token = source[paper[0] : paper[1]]
        text = text[: own[0]] + token + text[own[1] :]
        copied.append(token[7:-1].replace('"', ""))
    theirs, block = _read(source), _read(text)
    for key in ("company", "revision", "date"):
        if theirs[key] and not block[key]:
            block[key] = theirs[key]
            copied.append(key)
    write_text_atomic(child, _written(text, block), newline)
    return ", ".join(copied)
