"""One schematic sheet as items with their place in the file, and what touches what.

The sheet tools (move parts between sheets, move parts, delete, clean up) need to
know which wires, labels and marks belong to a part, and must change the file
without touching the bytes around their edit. ``Sheet`` reads the top-level items
with their text spans; ``islands`` groups what is connected on the sheet;
``Edits`` collects deletions, replacements and insertions and applies them once.

All coordinates are KiCad's internal units (0.1 um), as integers. KiCad compares
connection points exactly in these units, so this does as well:

- a wire end joins other wire ends, pins, sheet pins, labels and junctions at its point;
- a wire that only passes through a point joins what is there if a junction or a
  label sits on it, not if another wire merely ends or crosses there.

KiCad's netlist stays the authority: ``utils.netlist_proof`` compares it before and
after every edit that is planned with this model.
"""

from __future__ import annotations

import re
import uuid as uuid_module
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from commands.wire_dragger import WireDragger
from utils.file_io import read_text_preserve_newline
from utils.sexpr_format import (
    QUOTED_VALUE,
    QUOTED_VALUE_SKIP,
    escape_sexpr_string,
    unescape_sexpr_string,
)

IU = 10000  # internal units per mm
GRID = 12700  # KiCad's 1.27 mm connection grid

Point = Tuple[int, int]
Box = Tuple[int, int, int, int]  # x0, y0, x1, y1

_TOKEN = re.compile(rf"{QUOTED_VALUE_SKIP}|[()]")
_HEAD = re.compile(r"\(([^\s()\"]+)")
_NUM = r"(-?[\d.]+(?:[eE][-+]?\d+)?)"
_COORDS = re.compile(
    rf"{QUOTED_VALUE_SKIP}|\((at|xy|start|mid|end|center)\s+{_NUM}\s+{_NUM}(?=[\s)])"
)
_UUID = re.compile(r'^\(uuid\s+"?([^\s()"]+)"?\s*\)')
_PROPERTY = re.compile(rf"^\(property\s+(?:private\s+)?{QUOTED_VALUE}\s+{QUOTED_VALUE}")
_AT = re.compile(rf"^\(at\s+{_NUM}\s+{_NUM}(?:\s+{_NUM})?")
_XY = re.compile(rf"\(xy\s+{_NUM}\s+{_NUM}\s*\)")
_NAMED = re.compile(rf"^\([a-z_]+\s+{QUOTED_VALUE}")
_ETYPE = re.compile(r"^\(pin\s+(\S+)\s+(\S+)")

LABEL_KINDS = ("label", "global_label", "hierarchical_label")
#: Items that carry a net or say something about one.
_WIRED = LABEL_KINDS + ("wire", "bus", "bus_entry", "junction", "no_connect", "netclass_flag")
#: Drawing items without any electrical meaning.
GRAPHIC_KINDS = (
    "text",
    "text_box",
    "rectangle",
    "polyline",
    "arc",
    "circle",
    "bezier",
    "image",
    "table",
    "rule_area",
)


def iu(value: Any) -> int:
    return round(float(value) * IU)


def mm(value: int) -> str:
    """An internal-unit length as mm, without float noise."""
    text = f"{value / IU:.4f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def show(point: Point) -> str:
    return f"({mm(point[0])}, {mm(point[1])})"


def snap(value: int) -> int:
    """The nearest multiple of the connection grid."""
    return round(value / GRID) * GRID


def children(text: str, start: int = 0) -> List[Tuple[int, int]]:
    """Spans (end exclusive) of the direct child lists of the list at *start*."""
    found: List[Tuple[int, int]] = []
    depth = 0
    opened = 0
    for token in _TOKEN.finditer(text, start):
        mark = token.group()
        if mark == "(":
            depth += 1
            if depth == 2:
                opened = token.start()
        elif mark == ")":
            depth -= 1
            if depth == 1:
                found.append((opened, token.end()))
            elif depth == 0:
                break
    return found


def head(block: str) -> str:
    m = _HEAD.match(block)
    return m.group(1) if m else ""


def shifted(block: str, dx: int, dy: int) -> str:
    """*block* with every absolute coordinate moved by (dx, dy)."""

    def move(m: "re.Match[str]") -> str:
        if not m.group(1):
            return m.group()
        return f"({m.group(1)} {mm(iu(m.group(2)) + dx)} {mm(iu(m.group(3)) + dy)}"

    return _COORDS.sub(move, block) if dx or dy else block


def with_new_uuid(block: str) -> str:
    return re.sub(r'\(uuid\s+"?[^\s()"]+"?\s*\)', f'(uuid "{uuid_module.uuid4()}")', block, count=1)


def on_segment(p: Point, a: Point, b: Point) -> bool:
    """p lies on the segment a-b, ends included."""
    if (b[0] - a[0]) * (p[1] - a[1]) != (b[1] - a[1]) * (p[0] - a[0]):
        return False
    return min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


@dataclass(eq=False)
class Pin:
    """A connection point of a symbol or of a sheet block."""

    owner: "Item"
    number: str
    name: str
    at: Point
    out: Point  # unit vector pointing away from the body
    etype: str = ""
    root: Point = (0, 0)  # where the pin's line meets the body

    @property
    def is_sheet_pin(self) -> bool:
        return self.owner.kind == "sheet"

    @property
    def is_part(self) -> bool:
        """The pin belongs to a real part: not a power symbol, flag or sheet block."""
        return self.owner.kind == "symbol" and not self.owner.is_power

    def __str__(self) -> str:
        if self.is_sheet_pin:
            return f'sheet pin "{self.owner.name}.{self.name}"'
        named = f" {self.name}" if self.name not in ("", "~", self.number) else ""
        return f"{self.owner.name}.{self.number}{named}"


@dataclass(eq=False)
class Item:
    """One top-level element of the sheet. ``end`` is exclusive."""

    kind: str
    start: int
    end: int
    text: str
    uuid: str = ""
    points: Tuple[Point, ...] = ()
    #: label text, symbol reference or sheet name
    name: str = ""
    angle: int = 0
    # symbols
    value: str = ""
    lib_id: str = ""
    definition: str = ""  # key in lib_symbols: lib_name if there is one, else lib_id
    unit: int = 1
    is_power: bool = False
    names_net: bool = False  # a power symbol that names a net (not PWR_FLAG)
    is_local_power: bool = False
    known: bool = True  # its definition is in the file, so its pins are known
    box: Optional[Box] = None  # body of a symbol, frame of a sheet block
    pins: List[Pin] = field(default_factory=list)
    file: str = ""  # sheet blocks: Sheetfile
    shape: str = ""  # hierarchical and global labels
    texts: List[Box] = field(default_factory=list)  # estimated boxes of the visible texts

    @property
    def at(self) -> Point:
        return self.points[0] if self.points else (0, 0)

    def __str__(self) -> str:
        if self.kind in ("wire", "bus"):
            return f"{self.kind} {show(self.points[0])}-{show(self.points[-1])}"
        if self.kind in LABEL_KINDS:
            words = {"label": "label", "global_label": "global label"}
            return f'{words.get(self.kind, "hierarchical label")} "{self.name}" {show(self.at)}'
        if self.kind == "no_connect":
            return f"no-connect mark {show(self.at)}"
        if self.kind == "symbol":
            if self.is_power:
                return f"power symbol {self.value} ({self.name}) {show(self.at)}"
            return f"{self.name} {show(self.at)}"
        if self.kind == "sheet":
            return f'sheet block "{self.name}" {show(self.at)}'
        return f"{self.kind.replace('_', ' ')} {show(self.at)}"


@dataclass
class _Definition:
    text: str
    power: bool = False
    local_power: bool = False
    #: unit, body style, number, name, x, y, angle, electrical type, length
    pins: List[Tuple[int, int, str, str, float, float, float, str, float]] = field(
        default_factory=list
    )
    #: unit, body style, x, y of drawn corners
    corners: List[Tuple[int, int, float, float]] = field(default_factory=list)


_CORNER = re.compile(rf"{QUOTED_VALUE_SKIP}|\((?:start|mid|end|xy)\s+{_NUM}\s+{_NUM}\s*\)")
_CIRCLE = re.compile(rf"\(center\s+{_NUM}\s+{_NUM}\s*\)\s*\(radius\s+{_NUM}\s*\)")


def _definition(block: str) -> _Definition:
    out = _Definition(block)
    for s, e in children(block):
        child = block[s:e]
        kind = head(child)
        if kind == "power":
            out.power = True
            out.local_power = "local" in child
        elif kind == "symbol":
            m = _NAMED.match(child)
            tail = re.search(r"_(\d+)_(\d+)$", m.group(1)) if m else None
            unit, style = (int(tail.group(1)), int(tail.group(2))) if tail else (0, 0)
            for ps, pe in children(child):
                part = child[ps:pe]
                if head(part) != "pin":
                    for c in _CORNER.finditer(part):
                        if c.group(1):
                            out.corners.append((unit, style, float(c.group(1)), float(c.group(2))))
                    for c in _CIRCLE.finditer(part):
                        x, y, r = (float(v) for v in c.groups())
                        out.corners += [(unit, style, x - r, y - r), (unit, style, x + r, y + r)]
                    continue
                etype = _ETYPE.match(part)
                number = name = ""
                at = (0.0, 0.0, 0.0)
                length = 0.0
                for qs, qe in children(part):
                    piece = part[qs:qe]
                    what = head(piece)
                    if what == "at":
                        found = _AT.match(piece)
                        if found:
                            at = (
                                float(found.group(1)),
                                float(found.group(2)),
                                float(found.group(3) or 0),
                            )
                    elif what == "length":
                        length = float(piece[8:-1])
                    elif what in ("name", "number"):
                        named = _NAMED.match(piece)
                        text = unescape_sexpr_string(named.group(1)) if named else ""
                        if what == "name":
                            name = text
                        else:
                            number = text
                kind_of_pin = etype.group(1) if etype else ""
                out.pins.append((unit, style, number, name, *at, kind_of_pin, length))
    return out


def _text_box(words: str, at: Point, angle: int, block: str) -> List[Box]:
    """Roughly where a text is drawn: good enough to keep wires and parts off it."""
    size = re.search(rf"\(size\s+{_NUM}", block[block.find("(font") :] if "(font" in block else "")
    height = iu(size.group(1)) if size else GRID
    lines = words.split("\n")
    w, h = int(max(map(len, lines)) * height * 0.85), int(height * 1.6 * len(lines))
    if not w:
        return []
    justify = re.search(r"\(justify\s+([^)]*)\)", block)
    sides = justify.group(1).split() if justify else []
    if "left" in sides or "right" in sides:
        x0 = 0 if "left" in sides else -w
        if angle in (180, 270) and head(block) in LABEL_KINDS + ("text",):
            x0 = -w  # KiCad keeps such texts readable: they run back from the anchor
    else:
        x0 = -w // 2
    y0 = -h if "bottom" in sides else (0 if "top" in sides else -h // 2)
    if angle % 180 == 90:
        return [(at[0] + y0, at[1] - x0 - w, at[0] + y0 + h, at[1] - x0)]
    return [(at[0] + x0, at[1] + y0, at[0] + x0 + w, at[1] + y0 + h)]


class Sheet:
    """The items of one .kicad_sch text."""

    def __init__(self, text: str, path: Optional[Path] = None, newline: str = "\n") -> None:
        self.text = text
        self.path = path
        self.newline = newline
        self.uuid = ""
        self.paper = ""
        self.items: List[Item] = []
        self.definitions: Dict[str, _Definition] = {}
        self._lib_span: Optional[Tuple[int, int]] = None
        self.insert_at = 0  # where new items go
        self._read()

    @classmethod
    def load(cls, path: Path) -> "Sheet":
        text, newline = read_text_preserve_newline(Path(path))
        return cls(text, Path(path), newline)

    # -- reading -------------------------------------------------------------

    def _read(self) -> None:
        spans = children(self.text)
        tail: Optional[int] = None
        for start, end in spans:
            block = self.text[start:end]
            kind = head(block)
            if kind == "uuid":
                m = _UUID.match(block)
                self.uuid = m.group(1) if m else ""
            elif kind == "paper":
                self.paper = block
            elif kind == "lib_symbols":
                self._lib_span = (start, end)
                for s, e in children(block):
                    m = _NAMED.match(block[s:e])
                    if m:
                        key = unescape_sexpr_string(m.group(1))
                        self.definitions[key] = _definition(block[s:e])
            elif kind in ("sheet_instances", "symbol_instances", "embedded_fonts"):
                tail = start if tail is None else tail
        for start, end in spans:
            item = self._item(start, end)
            if item is not None:
                self.items.append(item)
        if tail is None:
            tail = self.text.rfind(")")
        self.insert_at = tail

    def _item(self, start: int, end: int) -> Optional[Item]:
        block = self.text[start:end]
        kind = head(block)
        if kind == "directive_label":
            kind = "netclass_flag"
        if kind not in _WIRED + GRAPHIC_KINDS + ("symbol", "sheet", "group"):
            return None
        item = Item(kind, start, end, block)
        spans = children(block)
        for s, e in spans:
            m = _UUID.match(block[s:e])
            if m:
                item.uuid = m.group(1)
            m = _AT.match(block[s:e])
            if m:
                item.points = ((iu(m.group(1)), iu(m.group(2))),)
                item.angle = int(float(m.group(3) or 0)) % 360
        if kind in ("wire", "bus"):
            item.points = tuple((iu(x), iu(y)) for x, y in _XY.findall(block))
        elif kind == "bus_entry":
            size = re.search(rf"\(size\s+{_NUM}\s+{_NUM}", block)
            if size:
                x, y = item.at
                item.points = ((x, y), (x + iu(size.group(1)), y + iu(size.group(2))))
        elif kind in LABEL_KINDS + ("text", "netclass_flag"):
            m = _NAMED.match(block)
            item.name = unescape_sexpr_string(m.group(1)) if m else ""
            shape = re.search(r"\(shape\s+(\w+)", block)
            item.shape = shape.group(1) if shape else ""
            item.texts = _text_box(item.name, item.at, item.angle, block)
        elif kind == "symbol":
            self._read_symbol(item, spans)
        elif kind == "sheet":
            self._read_sheet_block(item, spans)
        elif kind in GRAPHIC_KINDS and not item.points:
            points = [
                (iu(m.group(2)), iu(m.group(3))) for m in _COORDS.finditer(block) if m.group(1)
            ]
            item.points = tuple(points)
        return item

    def _read_symbol(self, item: Item, spans: List[Tuple[int, int]]) -> None:
        block = item.text
        lib_name = mirror = ""
        style = 1
        fields: List[str] = []
        for s, e in spans:
            child = block[s:e]
            what = head(child)
            if what in ("lib_id", "lib_name"):
                m = _NAMED.match(child)
                text = unescape_sexpr_string(m.group(1)) if m else ""
                if what == "lib_id":
                    item.lib_id = text
                else:
                    lib_name = text
            elif what == "mirror":
                mirror = child
            elif what == "unit":
                item.unit = int(re.sub(r"\D", "", child) or 1)
            elif what in ("convert", "body_style"):
                style = int(re.sub(r"\D", "", child) or 1)
            elif what == "property":
                fields.append(child)
                m = _PROPERTY.match(child)
                if m and m.group(1) == "Reference":
                    item.name = unescape_sexpr_string(m.group(2))
                elif m and m.group(1) == "Value":
                    item.value = unescape_sexpr_string(m.group(2))
        for child in fields:
            m = _PROPERTY.match(child)
            at = re.search(rf"\(at\s+{_NUM}\s+{_NUM}(?:\s+{_NUM})?", child)
            if not (m and at and m.group(2)) or re.search(r"\(hide\s+yes\)|\shide\s*\)", child):
                continue
            if m.group(1) == "Reference" and item.name.startswith("#"):
                continue
            turned = (int(float(at.group(3) or 0)) + item.angle) % 180
            where = (iu(at.group(1)), iu(at.group(2)))
            item.texts += _text_box(unescape_sexpr_string(m.group(2)), where, turned, child)
        item.definition = lib_name if lib_name in self.definitions else item.lib_id
        definition = self.definitions.get(item.definition)
        if definition is None:
            item.known = False
            item.is_power = item.name.startswith("#")
            item.names_net = item.is_power and "PWR_FLAG" not in (item.value, item.lib_id)
            return
        item.is_power = definition.power or item.name.startswith("#")
        item.is_local_power = definition.local_power
        sx, sy = item.at[0] / IU, item.at[1] / IU
        flips = ("x" in mirror.replace("mirror", ""), "y" in mirror)

        def world(px: float, py: float) -> Point:
            x, y = WireDragger.pin_world_xy(px, py, sx, sy, item.angle, *flips)
            return iu(x), iu(y)

        corners = [
            world(x, y)
            for u, s, x, y in definition.corners
            if u in (0, item.unit) and s in (0, style)
        ]
        for unit, body, number, name, x, y, angle, etype, length in definition.pins:
            if unit not in (0, item.unit) or body not in (0, style):
                continue
            end = world(x, y)
            # The pin's angle points from its end into the body.
            into = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}.get(int(angle) % 360, (1, 0))
            inner = world(x + into[0], y + into[1])
            out = (end[0] - inner[0], end[1] - inner[1])
            scale = max(abs(out[0]), abs(out[1])) or 1
            root = world(x + into[0] * length, y + into[1] * length)
            item.pins.append(
                Pin(
                    item,
                    number,
                    name,
                    end,
                    (round(out[0] / scale), round(out[1] / scale)),
                    etype,
                    root,
                )
            )
        if not corners:
            corners = [p.at for p in item.pins] or [item.at]
        xs, ys = [c[0] for c in corners], [c[1] for c in corners]
        item.box = (min(xs), min(ys), max(xs), max(ys))
        item.names_net = item.is_power and any(p.etype == "power_in" for p in item.pins)

    def _read_sheet_block(self, item: Item, spans: List[Tuple[int, int]]) -> None:
        block = item.text
        size = re.search(rf"\(size\s+{_NUM}\s+{_NUM}\s*\)", block)
        w, h = (iu(size.group(1)), iu(size.group(2))) if size else (0, 0)
        x, y = item.at
        item.box = (x, y, x + w, y + h)
        for s, e in spans:
            child = block[s:e]
            m = _PROPERTY.match(child)
            if m and m.group(1) in ("Sheetname", "Sheet name"):
                item.name = unescape_sexpr_string(m.group(2))
            elif m and m.group(1) in ("Sheetfile", "Sheet file"):
                item.file = unescape_sexpr_string(m.group(2))
            elif head(child) == "pin":
                named = re.match(rf"\(pin\s+{QUOTED_VALUE}\s+(\w+)", child)
                if not named:
                    continue
                at: Point = (0, 0)
                angle = 0
                for ps, pe in children(child):
                    found = _AT.match(child[ps:pe])
                    if found:
                        at = (iu(found.group(1)), iu(found.group(2)))
                        angle = int(float(found.group(3) or 0)) % 360
                out = {0: (1, 0), 90: (0, -1), 180: (-1, 0), 270: (0, 1)}.get(angle, (1, 0))
                item.pins.append(
                    Pin(
                        item, "", unescape_sexpr_string(named.group(1)), at, out, named.group(2), at
                    )
                )

    # -- lookups ---------------------------------------------------------------

    def of(self, *kinds: str) -> List[Item]:
        return [i for i in self.items if i.kind in kinds]

    @property
    def symbols(self) -> List[Item]:
        return [i for i in self.items if i.kind == "symbol"]

    @property
    def parts(self) -> List[Item]:
        return [i for i in self.symbols if not i.is_power]

    @property
    def blocks(self) -> List[Item]:
        return self.of("sheet")

    @property
    def wires(self) -> List[Item]:
        return self.of("wire")

    @property
    def pins(self) -> List[Pin]:
        return [p for i in self.items for p in i.pins]

    @property
    def unknown_symbols(self) -> List[str]:
        """References of symbols without a definition: their pins are unknown."""
        return sorted({s.name for s in self.symbols if not s.known})

    def islands(self) -> List["Island"]:
        return _islands(self)


@dataclass(eq=False)
class Island:
    """Everything joined by wires, junctions and touching points on one sheet."""

    items: List[Item] = field(default_factory=list)  # wires, labels, marks, junctions, buses
    pins: List[Pin] = field(default_factory=list)

    def of(self, *kinds: str) -> List[Item]:
        return [i for i in self.items if i.kind in kinds]

    @property
    def wires(self) -> List[Item]:
        return self.of("wire")

    @property
    def labels(self) -> List[Item]:
        return self.of(*LABEL_KINDS)

    @property
    def has_bus(self) -> bool:
        return bool(self.of("bus", "bus_entry"))

    @property
    def part_pins(self) -> List[Pin]:
        return [p for p in self.pins if p.is_part]

    @property
    def sheet_pins(self) -> List[Pin]:
        return [p for p in self.pins if p.is_sheet_pin]

    @property
    def power(self) -> List[Item]:
        """Power symbols and PWR_FLAGs on this island."""
        seen: List[Item] = []
        for p in self.pins:
            if p.owner.kind == "symbol" and p.owner.is_power and p.owner not in seen:
                seen.append(p.owner)
        return seen

    @property
    def anchored(self) -> bool:
        return any(p.is_part or p.is_sheet_pin for p in self.pins)

    @property
    def drivers(self) -> Set[str]:
        """What gives this island a meaning beyond itself: names, flags, net classes."""
        found = {f"{'local' if i.kind == 'label' else i.kind}:{i.name}" for i in self.labels}
        found |= {f"power:{s.value}" if s.names_net else "flag" for s in self.power}
        found |= {f"class:{i.name}" for i in self.of("netclass_flag")}
        return found

    @property
    def is_leftover(self) -> bool:
        """On no part and no sheet pin, and joining no two names: it does nothing."""
        return not self.anchored and not self.has_bus and len(self.drivers) < 2


def _islands(sheet: Sheet) -> List[Island]:
    nodes: List[Any] = [i for i in sheet.items if i.kind in _WIRED] + list(sheet.pins)
    parent = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    at: Dict[Point, List[int]] = {}
    rows: Dict[int, List[int]] = {}
    columns: Dict[int, List[int]] = {}
    slanted: List[int] = []
    grabbing: List[Tuple[int, Point]] = []
    for n, node in enumerate(nodes):
        if isinstance(node, Pin):
            at.setdefault(node.at, []).append(n)
            continue
        ends = (
            (node.points[0], node.points[-1])
            if node.kind in ("wire", "bus", "bus_entry") and node.points
            else node.points[:1]
        )
        for p in ends:
            at.setdefault(p, []).append(n)
        if node.kind in ("wire", "bus"):
            if ends[0][1] == ends[1][1]:
                rows.setdefault(ends[0][1], []).append(n)
            elif ends[0][0] == ends[1][0]:
                columns.setdefault(ends[0][0], []).append(n)
            else:
                slanted.append(n)
        elif node.kind in LABEL_KINDS + ("junction", "netclass_flag"):
            grabbing.append((n, node.at))
        elif node.kind == "bus_entry":
            grabbing.extend((n, p) for p in ends)
    for members in at.values():
        for other in members[1:]:
            parent[find(other)] = find(members[0])
    for n, p in grabbing:
        for w in rows.get(p[1], []) + columns.get(p[0], []) + slanted:
            if on_segment(p, nodes[w].points[0], nodes[w].points[-1]):
                parent[find(n)] = find(w)
    # A mark that lies on a wire belongs to it, though KiCad joins nothing there.
    found: Dict[int, Island] = {}
    for n, node in enumerate(nodes):
        island = found.setdefault(find(n), Island())
        (island.pins if isinstance(node, Pin) else island.items).append(node)
    return list(found.values())


# --------------------------------------------------------------------------- #
# Wires as a graph
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, eq=False)
class Edge:
    """A piece of a wire between two points where something is attached."""

    a: Point
    b: Point
    wire: Item
    index: int = 0


def wire_edges(island: Island) -> List[Edge]:
    """The island's wires, cut at the junctions and labels that sit on them."""
    cuts = [i.at for i in island.items if i.kind in LABEL_KINDS + ("junction", "netclass_flag")]
    edges: List[Edge] = []
    for wire in island.wires:
        a, b = wire.points[0], wire.points[-1]
        inside = {p for p in cuts if p not in (a, b) and on_segment(p, a, b)}
        order = sorted(inside, key=lambda p: abs(p[0] - a[0]) + abs(p[1] - a[1]))
        stops = [a, *order, b]
        for n, (p, q) in enumerate(zip(stops, stops[1:])):
            if p != q:
                edges.append(Edge(p, q, wire, n))
    return edges


def prune(edges: Iterable[Edge], keep: Set[Point]) -> List[Edge]:
    """*edges* without the branches that end at no point of *keep*."""
    left = list(edges)
    while True:
        degree: Dict[Point, int] = {}
        for e in left:
            degree[e.a] = degree.get(e.a, 0) + 1
            degree[e.b] = degree.get(e.b, 0) + 1
        kept = [
            e for e in left if (degree[e.a] > 1 or e.a in keep) and (degree[e.b] > 1 or e.b in keep)
        ]
        if len(kept) == len(left):
            return kept
        left = kept


def wire_block(a: Point, b: Point, template: Optional[str] = None) -> str:
    """A wire from *a* to *b*, in KiCad's own layout, or like the wire *template*."""
    points = f"(pts\n\t\t\t(xy {mm(a[0])} {mm(a[1])}) (xy {mm(b[0])} {mm(b[1])})\n\t\t)"
    if template:
        for s, e in children(template):
            if head(template[s:e]) == "pts":
                return with_new_uuid(template[:s] + points + template[e:])
    return (
        f"(wire\n\t\t{points}\n\t\t(stroke\n\t\t\t(width 0)\n\t\t\t(type default)\n\t\t)\n"
        f'\t\t(uuid "{uuid_module.uuid4()}")\n\t)'
    )


def junction_block(p: Point) -> str:
    return (
        f"(junction\n\t\t(at {mm(p[0])} {mm(p[1])})\n\t\t(diameter 0)\n"
        f'\t\t(color 0 0 0 0)\n\t\t(uuid "{uuid_module.uuid4()}")\n\t)'
    )


def label_block(name: str, p: Point, out: Point, kind: str = "label", shape: str = "") -> str:
    """A label at *p* whose text runs in the direction *out*."""
    angle = {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}.get(out, 0)
    justify = "right" if angle in (180, 270) else "left"
    if kind == "label":
        justify += " bottom"
    shaped = f"\t\t(shape {shape or 'bidirectional'})\n" if kind != "label" else ""
    return (
        f'({kind} "{escape_sexpr_string(name)}"\n{shaped}\t\t(at {mm(p[0])} {mm(p[1])} {angle})\n'
        "\t\t(effects\n\t\t\t(font\n\t\t\t\t(size 1.27 1.27)\n\t\t\t)\n"
        f"\t\t\t(justify {justify})\n\t\t)\n"
        f'\t\t(uuid "{uuid_module.uuid4()}")\n\t)'
    )


class Edits:
    """Changes to one sheet text, applied together so spans stay valid."""

    def __init__(self, sheet: Sheet) -> None:
        self.sheet = sheet
        self._spans: Dict[Tuple[int, int], Optional[str]] = {}
        self._new: List[str] = []
        self._gone: Set[str] = set()

    def __bool__(self) -> bool:
        return bool(self._spans or self._new)

    def delete(self, item: Item) -> None:
        self._spans[(item.start, item.end)] = None
        if item.uuid:
            self._gone.add(item.uuid)

    def replace(self, item: Item, block: str) -> None:
        if block != item.text:
            self._spans[(item.start, item.end)] = block

    def replace_span(self, start: int, end: int, block: str) -> None:
        self._spans[(start, end)] = block

    def shift(self, item: Item, dx: int, dy: int) -> None:
        self.replace(item, shifted(item.text, dx, dy))

    def insert(self, block: str) -> None:
        self._new.append(block)

    def keep_edges(self, all_edges: List[Edge], kept: Iterable[Edge]) -> None:
        """Cut the wires of *all_edges* back to the *kept* pieces."""
        self.place_edges(all_edges, {e: (0, 0) for e in kept})

    def place_edges(self, all_edges: List[Edge], shifts: Dict[Edge, Point]) -> None:
        """Move each wire piece by its entry in *shifts*; pieces without one are deleted."""
        by_wire: Dict[int, List[Edge]] = {}
        for e in all_edges:
            by_wire.setdefault(id(e.wire), []).append(e)
        for pieces in by_wire.values():
            self._cut(sorted(pieces, key=lambda e: e.index), shifts)

    def _cut(self, pieces: List[Edge], shifts: Dict[Edge, Point]) -> None:
        wire = pieces[0].wire
        runs: List[Tuple[Point, List[Edge]]] = []
        for e in pieces:
            by = shifts.get(e)
            if by is None:
                continue
            if runs and runs[-1][0] == by and runs[-1][1][-1].index == e.index - 1:
                runs[-1][1].append(e)
            else:
                runs.append((by, [e]))
        if not runs:
            self.delete(wire)
            return
        if len(runs[0][1]) == len(pieces):
            self.shift(wire, *runs[0][0])
            return
        for n, ((dx, dy), run) in enumerate(runs):
            a, b = run[0].a, run[-1].b
            block = wire_block((a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy), wire.text)
            if n == 0:
                if wire.uuid:
                    block = re.sub(r'\(uuid\s+"[^"]*"\)', f'(uuid "{wire.uuid}")', block, count=1)
                self._spans[(wire.start, wire.end)] = block
            else:
                self.insert(block)

    def _groups_without(self) -> None:
        """Take deleted items out of the groups that list them."""
        for group in self.sheet.of("group"):
            if (group.start, group.end) in self._spans:
                continue
            for s, e in children(group.text):
                if head(group.text[s:e]) != "members":
                    continue
                members = re.findall(r'"([^"]*)"', group.text[s:e])
                left = [m for m in members if m not in self._gone]
                if len(left) == len(members):
                    continue
                if left:
                    listed = "(members " + " ".join(f'"{m}"' for m in left) + ")"
                    self.replace(group, group.text[:s] + listed + group.text[e:])
                else:
                    self._spans[(group.start, group.end)] = None

    def apply(self) -> str:
        """The new text. Only the edited items differ from the old one."""
        self._groups_without()
        text = self.sheet.text
        out: List[str] = []
        at = 0
        spans: List[Tuple[int, int, Optional[str]]] = [
            (s, e, new) for (s, e), new in self._spans.items()
        ]
        if self._new:
            where = self.sheet.insert_at
            line = text.rfind("\n", 0, where) + 1
            block = "".join(f"\t{b}\n" for b in self._new)
            if text[line:where].strip():  # the file is on one line
                spans.append((where, where, "\n" + block))
            else:
                spans.append((line, line, block))
        for start, end, new in sorted(spans, key=lambda s: (s[0], s[1])):
            if new is None:
                while start > at and text[start - 1] in " \t":
                    start -= 1
                if start > at and text[start - 1] == "\n":
                    start -= 1
            out.append(text[at:start])
            out.append(new or "")
            at = end
        out.append(text[at:])
        result = "".join(out)
        if len(children(f"({result}\n)")) != 1:
            raise ValueError("internal error: the edited sheet is not one balanced list")
        return result


def fix_junctions(text: str, points: Iterable[Point]) -> str:
    """Set the junctions at *points* right: one where three ends meet, none elsewhere."""
    sheet = Sheet(text)
    edits = Edits(sheet)
    wires = sheet.wires
    pins = [p.at for p in sheet.pins]
    junctions: Dict[Point, List[Item]] = {}
    for j in sheet.of("junction"):
        junctions.setdefault(j.at, []).append(j)
    for p in sorted(set(points)):
        ends = through = 0
        for w in wires:
            if p in (w.points[0], w.points[-1]):
                ends += 1
            elif on_segment(p, w.points[0], w.points[-1]):
                through += 1
        count = ends + 2 * through + pins.count(p)
        if through and ends + pins.count(p) == 0:
            count = 0 if p not in junctions else count  # a crossing stays a crossing
        have = junctions.get(p, [])
        if count >= 3 and not have:
            edits.insert(junction_block(p))
        elif count < 3:
            for j in have:
                edits.delete(j)
    return edits.apply() if edits else text


def select_symbols(
    sheet: Sheet, references: Sequence[str], unit: Optional[int] = None
) -> Tuple[List[Item], List[str]]:
    """(placed units of *references*, references not on this sheet)."""
    wanted = [str(r) for r in references]
    found = [s for s in sheet.symbols if s.name in wanted and (unit is None or s.unit == int(unit))]
    names = {s.name for s in found}
    return found, [r for r in wanted if r not in names]
