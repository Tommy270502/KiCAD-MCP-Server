"""Where a part's Reference and Value are easiest to read.

The two names go beside the drawn body, on the side with the least in the way:
wires, pins, other parts, labels, notes and names already placed. What counts as
in the way is what ``check_schematic_legibility`` reports. Among free places the
customary one wins: right of a part standing in a vertical wire, above and below
one lying in a horizontal wire, over the top left corner of an IC.

Texts are measured by estimate, so each name is justified towards the part: the
end next to the body stays put whatever font the sheet is drawn with.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

import sexpdata
from commands.schematic_legibility import (
    Box,
    at_of,
    collect,
    field_box,
    find,
    first,
    hidden,
    justify,
    lib_bbox,
    lib_graphics,
    lib_segments,
    overlap,
    pin_segment,
    place_box,
    place_segments,
    segment_crosses_box,
    segments_box,
    text_size,
)
from commands.schematic_rectangles import _fmt
from commands.schematic_text_metrics import text_height, text_width
from commands.schematic_text_utils import (
    effective_field_justification,
    sheet_angle_to_stored_angle,
)
from commands.schematic_texts import _edit_child
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.sexpr_format import iter_child_offsets, match_paren

S = sexpdata.Symbol
NAMES = ("Reference", "Value")
_PITCHES = (2.54, 1.905)  # between the two names: KiCad's own, then a tighter one
_REACH = 15.0  # how far a name can stand off its part, its own length aside, mm
_HIT = 100  # any obstacle outweighs any preference
_PASSES = 4

Place = List[Tuple[float, float, str]]  # x, y and justification of each name


class Name(NamedTuple):
    key: str
    box: Box  # where it is now
    width: float
    height: float
    movable: bool


class Part(NamedTuple):
    start: int  # its text in the file
    end: int
    ref: str
    unit: int
    rot: float
    mirror: Optional[str]
    core: Box  # the drawn body without its pins
    lines: list  # everything drawn, pins included
    numbers: List[Box]  # room its pin numbers take
    pins: List[Tuple[float, float]]
    names: List[Name]  # the visible ones


def _is_yes(node: Any, tag: str) -> bool:
    flag = first(node, tag)
    return bool(flag and (len(flag) == 1 or str(flag[1]) == "yes"))


def _expanded(words: str, fields: Dict[str, Any]) -> str:
    """*words* with ${NAME} replaced by the part's own field of that name, as KiCad draws it."""
    own = {name.upper(): str(prop[2]) for name, prop in fields.items()}
    return re.sub(r"\$\{([^}]+)\}", lambda m: own.get(m[1].upper(), m[0]), words)


def _number_boxes(symbol: Any, unit: int, x: float, y: float, rot: float, mirror: Any) -> List[Box]:
    """Where KiCad writes the pin numbers: over a level pin, left of an upright one."""
    setting = first(symbol, "pin_numbers")
    if setting and (S("hide") in setting or _is_yes(setting, "hide")):
        return []
    boxes = []
    for pin in lib_graphics(symbol, unit, tags=("pin",)):
        x0, y0, x1, y1 = segments_box(place_segments(pin_segment(pin), x, y, rot, mirror))
        number = first(pin, "number")
        if hidden(pin) or not number or max(x1 - x0, y1 - y0) < 0.1:
            continue
        size = max(text_size(number))  # drawn just clear of the pin's line
        half, tall = text_width(str(number[1]), size) / 2, text_height(size) + 0.35
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        level = x1 - x0 > y1 - y0
        boxes.append(
            (cx - half, cy - tall, cx + half, cy)
            if level
            else (cx - tall, cy - half, cx, cy + half)
        )
    return boxes


def _parts(content: str) -> List[Part]:
    data = sexpdata.loads(content)
    library = first(data, "lib_symbols")
    symbols = {str(s[1]): s for s in find(library, "symbol")} if library else {}
    starts = [s for s in iter_child_offsets(content) if re.match(r"\(symbol\s", content[s : s + 8])]
    parts = []
    for start, node in zip(starts, find(data, "symbol")):
        lib_id = str((first(node, "lib_name") or first(node, "lib_id"))[1])
        drawing = symbols.get(lib_id)
        x, y, rot = at_of(node)
        unit = int(first(node, "unit")[1]) if first(node, "unit") else 1
        turned = first(node, "mirror")
        mirror = str(turned[1]) if turned else None
        fields = {str(p[1]): p for p in find(node, "property")}
        ref = str(fields["Reference"][2]) if "Reference" in fields else ""
        outline = drawing and (lib_bbox(drawing, unit, pins=False) or lib_bbox(drawing, unit))
        names = []
        for key in NAMES:
            prop = fields.get(key)
            if prop is None or hidden(prop) or not str(prop[2]).strip():
                continue
            px, py, angle = at_of(prop)
            words = _expanded(str(prop[2]), fields)
            box = field_box(px, py, angle, words, text_size(prop), justify(prop), rot, mirror)
            sides = sorted((box[2] - box[0], box[3] - box[1]))
            movable = not ref.startswith("#") and not _is_yes(prop, "do_not_autoplace")
            names.append(Name(key, box, sides[1], sides[0], movable))
        parts.append(
            Part(
                start,
                match_paren(content, start) + 1,
                ref,
                unit,
                rot,
                mirror,
                place_box(outline, x, y, rot, mirror) if outline else (x, y, x, y),
                place_segments(lib_segments(drawing, unit), x, y, rot, mirror) if drawing else [],
                _number_boxes(drawing, unit, x, y, rot, mirror) if drawing else [],
                [
                    place_segments(pin_segment(pin), x, y, rot, mirror)[0][0]
                    for pin in (lib_graphics(drawing, unit, tags=("pin",)) if drawing else [])
                ],
                names,
            )
        )
    return parts


def _places(part: Part, names: List[Name], gap: float) -> Iterator[Place]:
    """Each place worth trying for *names*, the customary ones first."""
    x0, y0, x1, y1 = part.core
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    count, half = len(names), max(n.height for n in names) / 2
    top, bottom = y0 - gap / 2 - half, y1 + gap / 2 + half

    def column(x: float, side: str, shift: float, pitch: float) -> Place:
        return [(x, cy + shift + (i - (count - 1) / 2) * pitch, side) for i in range(count)]

    def over(x: float, side: str, pitch: float) -> Place:
        return [(x, top - (count - 1 - i) * pitch, side) for i in range(count)]

    def under(x: float, side: str, pitch: float) -> Place:
        return [(x, bottom + i * pitch, side) for i in range(count)]

    def around(x: float, side: str) -> Place:
        return [(x, top, side), (x, bottom, side)][:count]

    left = any(px < x0 - 0.1 for px, _ in part.pins)
    right = any(px > x1 + 0.1 for px, _ in part.pins)
    upper = any(py < y0 - 0.1 for _, py in part.pins)
    lower = any(py > y1 + 0.1 for _, py in part.pins)

    for pitch in _PITCHES:
        beside = [
            column(x, side, shift, pitch)
            for shift in (0, -2.54, 2.54)
            for x, side in ((x1 + gap, "left"), (x0 - gap, "right"))
        ]
        corners = [
            over(x0, "left", pitch),
            over(x1, "right", pitch),
            around(x0, "left"),
            around(x1, "right"),
            under(x0, "left", pitch),
            under(x1, "right", pitch),
        ]
        middle = [around(cx, "center"), over(cx, "center", pitch), under(cx, "center", pitch)]
        # clear of an upright pin or wire in the middle of the body
        next_to_the_wire = [
            row(cx + away, side, pitch)
            for row in (over, under)
            for away, side in ((gap / 2, "left"), (-gap / 2, "right"))
        ]
        if not left and not right:
            order = beside + next_to_the_wire + corners + middle
        elif not upper and not lower and len(part.pins) <= 2:
            order = middle + corners + beside
        elif not right and len(part.pins) <= 4:  # a transistor: its free side
            order = beside + corners + middle + next_to_the_wire
        else:
            order = corners + middle + next_to_the_wire + beside
        yield from order


def _box_at(place: Tuple[float, float, str], name: Name) -> Box:
    x, y, side = place
    start = {"left": x, "right": x - name.width}.get(side, x - name.width / 2)
    return (start, y - name.height / 2, start + name.width, y + name.height / 2)


class _Surroundings:
    """What is drawn within reach of one part."""

    def __init__(self, part: Part, others: List[Part], sheet: Any, texts: List[Box]):
        x0, y0, x1, y1 = part.core
        reach = _REACH + max(name.width for name in part.names)
        window = (x0 - reach, y0 - reach, x1 + reach, y1 + reach)
        near = [p for p in others if p is not part and overlap(p.core, window)]
        self.solid = [part.core, *(p.core for p in near)]
        self.lines = [w for w in sheet.wires if segment_crosses_box(w, window)]
        for p in (part, *near):
            self.lines += p.lines
        self.texts = [t for t in texts if overlap(t, window)]
        self.texts += [n for p in (part, *near) for n in p.numbers]
        width, height = sheet.page
        self.frame = (10, 10, width - 10, height - 10)
        self.title_block = (width - 120, height - 44, width - 10, height - 10)

    def in_the_way(self, box: Box, names: List[Box]) -> int:
        # Two texts in one line need a gap to be read as two.
        spaced = (box[0] - 0.4, box[1], box[2] + 0.4, box[3])
        hits = sum(overlap(box, solid) for solid in self.solid)
        hits += sum(segment_crosses_box(line, box) for line in self.lines)
        hits += sum(overlap(spaced, text) for text in (*self.texts, *names))
        inside = box[0] >= self.frame[0] and box[1] >= self.frame[1]
        inside = inside and box[2] <= self.frame[2] and box[3] <= self.frame[3]
        return hits + (not inside) + overlap(box, self.title_block)


def _with_name(block: str, part: Part, key: str, place: Tuple[float, float, str]) -> str:
    """The symbol *block* with its field *key* level on the sheet at *place*."""
    x, y, side = place
    angle = sheet_angle_to_stored_angle(0, part.rot, part.mirror)
    # KiCad stores the justification in the symbol's frame, which turns with it.
    stored = side
    if side != "center":
        for stored in ("left", "right"):
            drawn = effective_field_justification(stored, "center", angle, part.rot, part.mirror)
            if drawn["horizontal"] == side:
                break

    def effects(old: Optional[str]) -> str:
        def side_only(old_justify: Optional[str]) -> Optional[str]:
            kept = ["mirror"] if "mirror" in (old_justify or "") else []
            tokens = ([] if stored == "center" else [stored]) + kept
            return f"(justify {' '.join(tokens)})" if tokens else None

        return _edit_child(old or "(effects (font (size 1.27 1.27)))", "justify", side_only)

    for start in iter_child_offsets(block):
        if re.match(rf'\(property\s+"{key}"', block[start:]):
            end = match_paren(block, start) + 1
            field = _edit_child(
                block[start:end],
                "at",
                lambda _: f"(at {_fmt(round(x, 3))} {_fmt(round(y, 3))} {_fmt(angle)})",
            )
            return block[:start] + _edit_child(field, "effects", effects) + block[end:]
    return block


def place_names(
    path: Path, wanted: Callable[[str, int], bool] = lambda ref, unit: True, gap: float = 1.27
) -> Dict[str, Any]:
    """Place the visible names of every part for which *wanted(reference, unit)* holds.

    Writes the sheet and returns ``{"parts", "fields", "crowded"}``: how many were
    placed, and the references with no free place beside them. Hidden names, names
    marked do_not_autoplace and power symbols stay as they are.
    """
    content, newline = read_text_preserve_newline(path)
    sheet = collect(path)
    parts = _parts(content)
    todo: Dict[int, List[Name]] = {}
    for i, part in enumerate(parts):
        names = [n for n in part.names if n.movable]
        if names and wanted(part.ref, part.unit):
            todo[i] = names

    fixed = [t.box for t in (*sheet.texts, *sheet.more_fields, *sheet.text_boxes) if not t.owner]
    fixed += [t.box for t in sheet.more_fields if t.owner]
    for i, part in enumerate(parts):
        moving = {n.key for n in todo.get(i, [])}
        fixed += [n.box for n in part.names if n.key not in moving]

    around = {i: _Surroundings(parts[i], parts, sheet, fixed) for i in todo}
    chosen: Dict[int, Place] = {}
    boxes: Dict[int, List[Box]] = {}
    hits: Dict[int, int] = {}
    for _ in range(_PASSES):  # a name placed later may take another one's place
        settled = True
        for i, names in todo.items():
            placed = [b for j, taken in boxes.items() if j != i for b in taken]
            best = None
            for rank, place in enumerate(_places(parts[i], names, gap)):
                spots = [_box_at(p, n) for p, n in zip(place, names)]
                in_the_way = sum(around[i].in_the_way(b, placed) for b in spots)
                if best is None or in_the_way * _HIT + rank < best[0]:
                    best = (in_the_way * _HIT + rank, in_the_way, place, spots)
            assert best is not None
            if chosen.get(i) != best[2]:
                settled = False
            _, hits[i], chosen[i], boxes[i] = best
        if settled:
            break

    for i in sorted(todo, key=lambda i: parts[i].start, reverse=True):
        part = parts[i]
        block = content[part.start : part.end]
        for name, spot in zip(todo[i], chosen[i]):
            block = _with_name(block, part, name.key, spot)
        content = content[: part.start] + block + content[part.end :]
    if todo:
        write_text_atomic(path, content, newline)
    return {
        "parts": len(todo),
        "fields": sum(len(names) for names in todo.values()),
        "crowded": sorted({parts[i].ref for i in todo if hits[i]}),
    }
