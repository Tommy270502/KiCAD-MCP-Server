"""``place_block`` and ``list_blocks``: ready-made circuits, drawn with wires and checked.

The block is drawn on a temporary copy of the project. There KiCad's netlist has to agree
with the block's own net list and with every connection that existed before, and ERC may
show no new error except what the caller still has to connect. Only then is the sheet
replaced, in one step; until then the design's files are only read.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import sexpdata
from commands.circuit_block_library import (
    BLOCKS,
    HEAD,
    BlockError,
    Draw,
    Point,
    Port,
    Sheet,
    Symbol,
    r2,
    read_symbol,
)
from commands.circuit_model import (
    Circuit,
    CircuitError,
    clean_name,
    kids,
    load_circuit,
    parse,
)
from commands.dynamic_symbol_loader import DynamicSymbolLoader
from commands.schematic_drawn_text import plot_sheet, read_drawn_texts
from commands.schematic_field_placer import place_names
from commands.schematic_legibility import check_legibility, collect, lib_bbox, place_box
from commands.wire_manager import _text_insert
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.sexpr_format import escape_sexpr_string
from utils.sheet_tree import instance_paths, sheet_tree
from utils.symbol_instances import ReferenceAllocator, project_references

logger = logging.getLogger("kicad_interface")

GRID = 1.27
Box = Tuple[float, float, float, float]

_LABELS = ("label", "global_label", "hierarchical_label")


def _num(value: float) -> str:
    return f"{round(value, 2):g}"


def _at(point: Sequence[float]) -> str:
    return f"({_num(point[0])}, {_num(point[1])})"


def _snap(value: float) -> float:
    return r2(round(value / GRID) * GRID)


# --------------------------------------------------------------------------- #
# The sheet a block is drawn on
# --------------------------------------------------------------------------- #


class LibrarySheet(Sheet):
    """An empty sheet: symbols come from the libraries. Used for the sizes in list_blocks."""

    def __init__(self, project: Optional[Path] = None):
        self.loader = DynamicSymbolLoader(project)
        self._symbols: Dict[str, Symbol] = {}

    def symbol(self, lib_id: str) -> Symbol:
        if lib_id not in self._symbols:
            library, _, name = lib_id.partition(":")
            block = self.loader.extract_symbol_from_library(library, name) if name else None
            if not block:
                raise BlockError(
                    f'symbol {lib_id!r} was not found; write it as "Library:Symbol" '
                    "(search_symbols finds it)"
                )
            self._symbols[lib_id] = read_symbol(lib_id, block)
        return self._symbols[lib_id]

    def _library_power(self, net: str, supply: bool) -> Tuple[str, str]:
        if supply or re.match(r"[+-]\d|GND|V[A-Z]{2}", net):
            if self.loader.extract_symbol_from_library("power", net):
                return "power", f"power:{net}"
        return "label", ""

    def style(self, net: str, supply: bool) -> Tuple[str, str]:
        return self._library_power(net, supply)

    def exists(self, net: str) -> bool:
        return False

    def driven(self, net: str) -> bool:
        return False


class ProjectSheet(LibrarySheet):
    """A sheet of a design: names keep the kind of label they already have there."""

    def __init__(self, project: Path, circuit: Circuit, uses: List[str]):
        super().__init__(project)
        self.circuit, self.uses = circuit, uses

    def style(self, net: str, supply: bool) -> Tuple[str, str]:
        kinds = set()
        for n in self.circuit.nets:
            for s in n.symbols:
                if not s.is_flag and clean_name(s.name) == net:
                    return "power", s.lib_id
            for x in n.labels:
                if clean_name(x.text) == net:
                    if x.kind == "global_label":
                        kinds.add("global_label")
                    elif x.sheet in self.uses:
                        kinds.add("label")
        for kind in ("label", "global_label"):
            if kind in kinds:
                return kind, ""
        return self._library_power(net, supply)

    def _nets(self, net: str) -> List[Any]:
        return [
            n
            for n in self.circuit.nets
            if any(not s.is_flag and clean_name(s.name) == net for s in n.symbols)
            or any(
                clean_name(x.text) == net and (x.kind == "global_label" or x.sheet in self.uses)
                for x in n.labels
            )
        ]

    def exists(self, net: str) -> bool:
        return bool(self._nets(net))

    def driven(self, net: str) -> bool:
        return any(n.flagged or any(p.type == "power_out" for p in n.pins) for n in self._nets(net))


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #


def _label_box(x: float, y: float, angle: int, text: str, kind: str) -> Box:
    length = len(text) * 1.25 + (1.0 if kind == "label" else 4.0)
    low, high = (-2.0, 0.6) if kind == "label" else (-1.6, 1.6)
    if angle == 180:
        return x - length, y + low, x, y + high
    if angle == 90:
        return x + low, y - length, x + high, y
    if angle == 270:
        return x + low, y, x + high, y + length
    return x, y + low, x + length, y + high


def _body(symbol: Symbol, x: float, y: float, rot: int, mirror: bool) -> Box:
    box = lib_bbox(sexpdata.loads(symbol.block), 1) or (-2.54, -2.54, 2.54, 2.54)
    x0, y0, x1, y1 = place_box(box, x, y, rot, "y" if mirror else None)
    return x0, y0, x1, y1


def _bounds(d: Draw) -> Box:
    """Everything the block draws, with room for the parts' names."""
    boxes: List[Box] = []
    for part in d.parts:
        x0, y0, x1, y1 = _body(part.symbol, part.x, part.y, part.rot, part.mirror)
        if len(part.symbol.pins) == 2 and y1 - y0 > x1 - x0:  # names beside a standing part
            x1 += 2 + 1.25 * max(4, len(part.value))
        elif len(part.symbol.pins) == 2:
            y0 -= 4
        boxes.append((x0, y0, x1, y1))
    for mark in d.power:
        half = max(2.0, len(mark.value) * 0.65)
        down = mark.y + (5.0 if mark.rot == 180 or mark.value.upper().startswith("GND") else 0.0)
        up = mark.y - (0.0 if down > mark.y else 5.0)
        boxes.append((mark.x - half, up, mark.x + half, down))
    boxes += [_label_box(m.x, m.y, m.angle, m.text, m.kind) for m in d.labels]
    boxes += [
        (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])) for a, b in d.wires
    ]
    text, x = d.heading
    boxes.append((x, HEAD - 2.54, x + len(text) * 2.0, HEAD))
    x0, y0, x1, y1 = (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )
    return x0, y0, x1, y1


def _existing(path: Path) -> Tuple[Tuple[float, float], List[Box]]:
    """The page and the boxes of what is on it, the title block included."""
    sheet = collect(path)
    boxes: List[Box] = [tuple(b[1]) for b in sheet.bodies]  # type: ignore[misc]
    boxes += [t.box for t in (*sheet.texts, *sheet.more_fields, *sheet.text_boxes)]
    boxes += [
        (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])) for a, b in sheet.wires
    ]
    tree = parse(read_text_preserve_newline(path)[0])
    for block in kids(tree, "sheet"):
        at, size = kids(block, "at"), kids(block, "size")
        if at and size:
            x, y = float(at[0][1]), float(at[0][2])
            boxes.append((x, y - 2.54, x + float(size[0][1]), y + float(size[0][2]) + 2.54))
    width, height = sheet.page
    boxes.append((width - 120, height - 44, width, height))
    return (width, height), boxes


def _free(
    area: Tuple[float, float], page: Tuple[float, float], boxes: List[Box], at: Point
) -> bool:
    x0, y0 = at
    x1, y1 = x0 + area[0], y0 + area[1]
    if x0 < 11 or y0 < 11 or x1 > page[0] - 11 or y1 > page[1] - 11:
        return False
    gap = 2.54
    return not any(
        x0 - gap < b[2] and b[0] < x1 + gap and y0 - gap < b[3] and b[1] < y1 + gap for b in boxes
    )


def _find_place(
    area: Tuple[float, float], page: Tuple[float, float], boxes: List[Box]
) -> Optional[Point]:
    y = 12.7
    while y + area[1] < page[1] - 11:
        x = 12.7
        while x + area[0] < page[0] - 11:
            if _free(area, page, boxes, (x, y)):
                return r2(x), r2(y)
            x += 5.08
        y += 5.08
    return None


def _move(d: Draw, dx: float, dy: float) -> None:
    def moved(p: Point) -> Point:
        return r2(p[0] + dx), r2(p[1] + dy)

    for item in (*d.parts, *d.power, *d.labels):
        item.x, item.y = moved((item.x, item.y))
    d.wires = [(moved(a), moved(b)) for a, b in d.wires]
    d.marks = [moved(p) for p in d.marks]
    for port in d.ports:
        port.at = moved(port.at)


def _pieces(d: Draw) -> Tuple[List[Tuple[Point, Point]], List[Point]]:
    """The wires cut wherever something connects, and the junctions they need."""
    pins = {part.at(pin) for part in d.parts for pin in part.symbol.pins}
    spots: Counter = Counter()
    for part in d.parts:
        spots.update({part.at(pin) for pin in part.symbol.pins})
    spots.update((m.x, m.y) for m in d.power)
    cuts: Set[Point] = pins | {(m.x, m.y) for m in d.power}
    cuts |= {p for wire in d.wires for p in wire}
    pieces: Set[Tuple[Point, Point]] = set()
    for a, b in d.wires:
        a, b = min(a, b), max(a, b)
        inside = [
            p for p in cuts if a[0] <= p[0] <= b[0] and a[1] <= p[1] <= b[1] and p not in (a, b)
        ]
        line = [a, *sorted(inside), b]
        pieces |= set(zip(line, line[1:]))
    ends: Counter = Counter(p for piece in pieces for p in piece)
    junctions = [p for p, n in ends.items() if n + spots[p] >= 3]
    return sorted(pieces), sorted(junctions)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #


def _file_text(d: Draw) -> str:
    """Wires, junctions, labels, marks and heading as they stand in the file."""

    def uid() -> str:
        return f'(uuid "{uuid.uuid4()}")'

    out: List[str] = []
    pieces, junctions = _pieces(d)
    for a, b in pieces:
        out.append(
            f"  (wire (pts (xy {_num(a[0])} {_num(a[1])}) (xy {_num(b[0])} {_num(b[1])}))\n"
            f"    (stroke (width 0) (type default))\n    {uid()}\n  )\n"
        )
    for p in junctions:
        out.append(
            f"  (junction (at {_num(p[0])} {_num(p[1])}) (diameter 0) (color 0 0 0 0)\n"
            f"    {uid()}\n  )\n"
        )
    for m in d.labels:
        side = "right" if m.angle in (180, 270) else "left"
        text = escape_sexpr_string(m.text.replace("/", "{slash}"))
        shape = "" if m.kind == "label" else " (shape passive)"
        bottom = " bottom" if m.kind == "label" else ""
        out.append(
            f'  ({m.kind} "{text}"{shape} (at {_num(m.x)} {_num(m.y)} {m.angle})\n'
            f"    (effects (font (size 1.27 1.27)) (justify {side}{bottom}))\n    {uid()}\n  )\n"
        )
    for p in d.marks:
        out.append(f"  (no_connect (at {_num(p[0])} {_num(p[1])}) {uid()})\n")
    text, x = d.heading
    out.append(
        f'  (text "{escape_sexpr_string(text)}" (exclude_from_sim no)\n'
        f"    (at {_num(x)} {_num(d.heading_y)} 0)\n"
        f"    (effects (font (size 2 2)) (justify left bottom))\n    {uid()}\n  )\n"
    )
    return "".join(out)


def _write(path: Path, d: Draw, loader: DynamicSymbolLoader) -> None:
    items = [
        (p.symbol.lib_id, p.ref, p.value, p.footprint, p.x, p.y, p.rot, p.mirror) for p in d.parts
    ]
    items += [(m.lib_id, m.ref, m.value, "", m.x, m.y, m.rot, False) for m in d.power]
    for lib_id, ref, value, footprint, x, y, rot, mirror in items:
        library, _, name = lib_id.partition(":")
        if not loader.add_component(
            path, library, name, ref, value, footprint, x, y, angle=rot, mirror_y=mirror
        ):
            raise BlockError(f"{ref} ({lib_id}) could not be written")
    _text_insert(path, _file_text(d))
    parse(read_text_preserve_newline(path)[0])


def _references(d: Draw, refs: Dict[str, str], used: Set[str]) -> None:
    roles = [p.role for p in d.parts]
    unknown = [r for r in refs if r not in roles]
    if unknown:
        raise BlockError(
            f"refs: no part {', '.join(unknown)} in this block; it has {', '.join(roles)}"
        )
    taken = [v for v in refs.values() if v in used]
    if taken or len(set(refs.values())) != len(refs):
        raise BlockError(f"refs: {', '.join(taken) or 'a reference'} is already used")
    if any(not re.fullmatch(r"[A-Za-z]+\d+", str(v)) for v in refs.values()):
        raise BlockError('refs: write a reference with its number, for example {"r1": "R7"}')
    allocator = ReferenceAllocator([*used, *refs.values()])
    for part in d.parts:
        part.ref = refs.get(part.role) or allocator.next_free(part.symbol.prefix)
    for mark in d.power:
        prefix = "#FLG" if mark.value == "PWR_FLAG" else "#PWR"
        mark.ref = allocator.next_free(prefix, zero=True)


# --------------------------------------------------------------------------- #
# Checking
# --------------------------------------------------------------------------- #


def _copy_project(root: Optional[Path], sheet: Path, folder: Path) -> Tuple[Path, Path]:
    """The project's schematics below *folder*; returns the copies of root and sheet."""
    top = (root or sheet).resolve()
    files = [p.resolve() for p in (sheet_tree(top) if root else [top])]
    if sheet.resolve() not in files:
        files.append(sheet.resolve())
    folders = {p.parent for p in files}
    base = top.parent
    while not all(f == base or base in f.parents for f in folders):
        base = base.parent
    extra = [p for f in {top.parent, sheet.resolve().parent} for p in f.glob("*.kicad_pro")]
    extra += [p for p in (top.parent / n for n in ("sym-lib-table", "fp-lib-table")) if p.is_file()]
    for source in dict.fromkeys([*files, *extra]):
        if base != source.parent and base not in source.parents:
            continue
        target = folder / source.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return folder / top.relative_to(base), folder / sheet.resolve().relative_to(base)


def _check_nets(d: Draw, before: Circuit, after: Circuit, use: str) -> List[str]:
    """Differences between KiCad's netlist and what the block means to connect."""
    wrong: List[str] = []
    role_of = {p.ref: p.role for p in d.parts}
    ref_of = {p.role: p.ref for p in d.parts}
    new = {}
    for part in after.parts:
        if part.ref in role_of and part.sheet == use:
            for pin in part.pins:
                new[(role_of[part.ref], pin.num)] = pin
    declared: Dict[Tuple[str, str], str] = {}
    owner: Dict[int, str] = {}
    for key, members in d.joins.items():
        nets = {}
        for member in members:
            declared[member] = key
            found = new.get(member)
            if found is None:
                wrong.append(f"{ref_of[member[0]]}.{member[1]} is missing in the netlist")
            else:
                nets[id(found.net)] = found.net
        if len(nets) > 1:
            pins = ", ".join(f"{ref_of[r]}.{n}" for r, n in members)
            wrong.append(f"{pins} should be one net and are {len(nets)}")
        for ident, net in nets.items():
            name = d.names.get(key)
            other = owner.setdefault(ident, key)
            if other != key and (name is None or d.names.get(other) != name):
                wrong.append(f"{name or key} and {d.names.get(other, other)} are joined")
            if name is not None and name not in [clean_name(n) for n in net.names]:
                wrong.append(f"the net of {key} is {clean_name(net.short)}, not {name}")
            if name is None:
                strangers = [p.label for p in net.pins if p.part.ref not in role_of]
                if strangers:
                    wrong.append(f"{key} touches {', '.join(strangers[:4])}")
    for member, pin in new.items():
        if member not in declared and len(pin.net.pins) > 1:
            if any(p.part is not pin.part for p in pin.net.pins):
                wrong.append(
                    f"{pin.label} should be open but is on net {clean_name(pin.net.short)}"
                )

    # Every connection that was there before must be there still, and none may be added.
    unclear = {r for r in before.duplicates} | {p.ref for p in before.parts if "?" in p.ref}
    now = {
        (part.ref, part.sheet, pin.num): id(pin.net) for part in after.parts for pin in part.pins
    }
    seen: Dict[int, str] = {}
    for net in before.nets:
        places = {
            now.get((p.part.ref, p.part.sheet, p.num))
            for p in net.pins
            if p.part.ref not in unclear
        }
        if not places:
            continue
        name = clean_name(net.short)
        if len(places) > 1 or None in places:
            wrong.append(f"the existing net {name} would be split")
            continue
        ident = next(p for p in places if p is not None)
        if ident in seen:
            wrong.append(f"the existing nets {seen[ident]} and {name} would be joined")
        seen[ident] = name
    return wrong


def _erc(root: Path) -> List[Dict[str, Any]]:
    from commands.quality_handlers import _run_erc_report  # imports this module

    run = _run_erc_report(root)
    if not run.get("success"):
        raise BlockError(f"not verified: ERC did not run ({run.get('message')})")
    found = []
    report = run["report"]
    for sheet in [
        {"path": "", "violations": report.get("violations")},
        *(report.get("sheets") or []),
    ]:
        for v in sheet.get("violations") or []:
            items = v.get("items") or []
            key = (
                str(sheet.get("path", "")),
                str(v.get("type")),
                tuple(sorted(f"{i.get('description')} {i.get('pos')}" for i in items)),
            )
            text = "; ".join(str(i.get("description", "")) for i in items)
            found.append(
                {
                    "key": key,
                    "type": str(v.get("type")),
                    "severity": v.get("severity"),
                    "text": text,
                }
            )
    return found


def _legibility(path: Path) -> Counter:
    svg, _reason = plot_sheet(path)
    result = check_legibility(path, 1000, read_drawn_texts(svg) if svg else None)
    return Counter(f"{p['kind']}: {p['items']}" for p in result["problems"])


# --------------------------------------------------------------------------- #
# The tools
# --------------------------------------------------------------------------- #


def _fail(message: str) -> Dict[str, Any]:
    return {"success": False, "message": message}


def _checked(params: Dict[str, Any]) -> Tuple[str, Dict[str, Any], Dict[str, Any], Dict[str, str]]:
    name = str(params.get("block") or "")
    if name not in BLOCKS:
        raise BlockError(f"block {name!r} is unknown. Blocks: {', '.join(BLOCKS)}")
    block = BLOCKS[name]
    groups = []
    for key, known in (("nets", block.nets), ("values", block.values), ("refs", None)):
        given = params.get(key) or {}
        if not isinstance(given, dict):
            raise BlockError(
                f'{key} is an object, for example {{"{next(iter(known or ["r1"]))}": ...}}'
            )
        unknown = [k for k in given if known is not None and k not in known]
        if unknown:
            raise BlockError(
                f"{key}: {name} has no {', '.join(unknown)}; it takes "
                f"{', '.join(known or {}) or 'none'}"
            )
        groups.append(dict(given))
    return name, groups[0], groups[1], groups[2]


def _position(value: Any) -> Optional[Point]:
    if value is None:
        return None
    try:
        x, y = (value["x"], value["y"]) if isinstance(value, dict) else value
        return _snap(float(x)), _snap(float(y))
    except (KeyError, TypeError, ValueError):
        raise BlockError("at is the top left corner in mm: [50.8, 25.4]") from None


def place_block(params: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return _place(params)
    except (BlockError, CircuitError) as exc:
        return _fail(f"{exc}\nNothing was written.")


def _place(params: Dict[str, Any]) -> Dict[str, Any]:
    name, nets, values, refs = _checked(params)
    given = params.get("schematicPath")
    if not given or not Path(str(given)).is_file():
        raise BlockError(f"schematic not found: {given}")
    sheet = Path(str(given)).resolve()
    at = _position(params.get("at"))
    dry = bool(params.get("dryRun", False))
    original, newline = read_text_preserve_newline(sheet)
    root, _paths = instance_paths(sheet)

    with tempfile.TemporaryDirectory(prefix="kicad-block-") as tmp:
        copy_root, copy = _copy_project(root, sheet, Path(tmp))
        before = load_circuit(copy)
        uses = before.uses.get(str(copy.resolve())) or ["/"]
        paper = ProjectSheet((root or sheet).resolve().parent, before, uses)
        d = Draw(paper, nets, values)
        BLOCKS[name].draw(d)

        # Its place
        box = _bounds(d)
        area = (r2(box[2] - box[0]), r2(box[3] - box[1]))
        page, taken = _existing(copy)
        if at is None:
            at = _find_place(area, page, taken)
            if at is None:
                raise BlockError(
                    f"no free place of {_num(area[0])} x {_num(area[1])} mm on this sheet; use a "
                    "larger page (set_schematic_paper) or another sheet"
                )
        elif not _free(area, page, taken, at):
            other = _find_place(area, page, taken)
            raise BlockError(
                f"the block needs {_num(area[0])} x {_num(area[1])} mm; at {_at(at)} that covers "
                "other items, the title block or the page edge. "
                + (
                    f"Free: at [{_num(other[0])}, {_num(other[1])}]."
                    if other
                    else "This sheet has no free place; use a larger page (set_schematic_paper)."
                )
            )
        dx, dy = _snap(at[0] - box[0]), _snap(at[1] - box[1])
        _move(d, dx, dy)
        d.heading = (d.heading[0], r2(d.heading[1] + dx))
        d.heading_y = r2(d.heading_y + dy)

        # Drawing and checking on the copy
        _references(d, refs, project_references(root, sheet))
        erc_before = Counter(v["key"] for v in _erc(copy_root))
        ugly_before = _legibility(copy)
        _write(copy, d, paper.loader)
        new_refs = {p.ref for p in d.parts}
        place_names(copy, lambda ref, unit: ref in new_refs)
        after = load_circuit(copy)
        wrong = _check_nets(d, before, after, uses[0])
        if wrong:
            raise BlockError(
                "KiCad's netlist does not match the block: "
                + "; ".join(wrong[:6])
                + (f"; and {len(wrong) - 6} more" if len(wrong) > 6 else "")
            )
        errors, unfed, waiting = [], False, []
        left = Counter(erc_before)
        warnings: Counter = Counter()
        for v in _erc(copy_root):
            if left[v["key"]] > 0:
                left[v["key"]] -= 1
            elif v["severity"] != "error":
                warnings[v["type"]] += 1
            elif v["type"] == "power_pin_not_driven":
                unfed = True
            elif v["type"] == "pin_not_connected" and any(
                re.search(rf"\b{r}\b", v["text"]) for r in new_refs
            ):
                waiting.append(v["text"])
            else:
                errors.append(f"{v['type']} ({v['text']})")
        if errors:
            raise BlockError(
                f"ERC shows {len(errors)} new error{'s' if len(errors) > 1 else ''}: "
                + "; ".join(errors[:5])
                + (f"; and {len(errors) - 5} more" if len(errors) > 5 else "")
            )
        ugly = _legibility(copy) - ugly_before
        text, _ = read_text_preserve_newline(copy)

    if not dry:
        if read_text_preserve_newline(sheet)[0] != original:
            raise BlockError("the sheet was changed by something else in the meantime; try again")
        write_text_atomic(sheet, text, newline)

    count = len(d.parts)
    lines = [
        f"{'Dry run, nothing written: ' if dry else 'Placed '}{name} on {sheet.name}, "
        f"{count} part{'' if count == 1 else 's'}; KiCad's netlist agrees, no new ERC error"
    ]
    lines.append("parts: " + ", ".join(f"{p.ref} {p.value} ({p.role})" for p in d.parts))
    lines.append("ports: " + ", ".join(_ports(d.ports)))
    lines.append(
        f"area: {_at(at)} to {_at((at[0] + area[0], at[1] + area[1]))}, "
        f"{_num(area[0])} x {_num(area[1])} mm"
    )
    if d.datasheet:
        lines.append("take from the datasheet: " + "; ".join(d.datasheet))
    lines += [f"note: {n}" for n in d.notes]
    bare = [p.ref for p in d.parts if not p.footprint]
    if bare:
        lines.append(f"no footprint yet: {', '.join(bare)}")
    if unfed:
        supplies = _unfed(d, after)
        lines.append(
            "still to be supplied: "
            + (", ".join(supplies) or "a supply net")
            + " (wire the source, or add one PWR_FLAG if it comes from outside)"
        )
    lonely = _lonely(d, after)
    if lonely:
        lines.append("so far only on this block: " + ", ".join(lonely))
    if waiting:
        lines.append(f"open pins: {'; '.join(waiting)}")
    remarks = {k: n for k, n in warnings.items() if k != "isolated_pin_label"}
    if remarks:
        lines.append(
            "new ERC warnings: " + ", ".join(f"{n} x {k}" for k, n in sorted(remarks.items()))
        )
    if ugly:
        lines.append(
            f"legibility: {sum(ugly.values())} new problem(s): " + "; ".join(list(ugly)[:5])
        )
    return {
        "success": True,
        "message": lines[0],
        "report": "\n".join(lines),
        "dryRun": dry,
        "parts": {p.role: p.ref for p in d.parts},
        "ports": [{"port": p.key, "net": p.net, "at": list(p.at)} for p in d.ports],
        "area": {"x": at[0], "y": at[1], "width": area[0], "height": area[1]},
    }


def _ports(ports: List[Port]) -> List[str]:
    return [f"{p.key} = {p.net} {_at(p.at)}" for p in ports]


def _unfed(d: Draw, after: Circuit) -> List[str]:
    names = set(d.names.values())
    found = []
    for net in after.nets:
        mine = names & {clean_name(n) for n in net.names}
        asks = any(not s.is_flag for s in net.symbols) or any(
            p.type == "power_in" for p in net.pins
        )
        if mine and asks and not net.flagged and not any(p.type == "power_out" for p in net.pins):
            found += sorted(mine)
    return list(dict.fromkeys(found))


def _lonely(d: Draw, after: Circuit) -> List[str]:
    """Named signals that reach no part outside the block yet."""
    refs, seen = {p.ref for p in d.parts}, defaultdict(bool)
    ports = {p.net for p in d.ports}
    for net in after.nets:
        for name in ports & {clean_name(n) for n in net.names}:
            power = any(not s.is_flag for s in net.symbols)
            seen[name] |= power or any(p.part.ref not in refs for p in net.pins)
    return sorted(n for n in ports if not seen[n])


def list_blocks(params: Dict[str, Any]) -> Dict[str, Any]:
    wanted = params.get("block")
    if wanted and wanted not in BLOCKS:
        return _fail(f"block {wanted!r} is unknown. Blocks: {', '.join(BLOCKS)}")
    chosen = {wanted: BLOCKS[wanted]} if wanted else BLOCKS
    lines = [
        f"{len(chosen)} block{'' if len(chosen) == 1 else 's'} for place_block. "
        "Defaults in brackets; values are starting points."
    ]
    paper = LibrarySheet()
    for name, block in chosen.items():
        try:
            d = Draw(paper, {}, dict(block.example))
            block.draw(d)
            box = _bounds(d)
            size = f"about {box[2] - box[0]:.0f} x {box[3] - box[1]:.0f} mm"
        except Exception as exc:  # noqa: BLE001 - the list is useful without the size
            logger.warning(f"list_blocks: size of {name} unknown: {exc}")
            size = "size unknown (KiCad's symbol libraries were not found)"
        lines.append(f"{name}: {block.purpose}; {size}")
        lines.append("  nets: " + "; ".join(f"{k}: {v}" for k, v in block.nets.items()))
        if block.values:
            lines.append("  values: " + "; ".join(f"{k}: {v}" for k, v in block.values.items()))
    return {"success": True, "message": lines[0], "report": "\n".join(lines)}
