"""One schematic sheet as wires, pins and names, and KiCad's netlist of its project.

``schematic_autowire`` plans on this model. It answers three questions: where is
``U2.VIN``, what is joined to what by the drawing (``Drawing.group_of``), and what
does KiCad say (``Project.netlist``). The last one decides; the drawing only says
which wires belong to a net.

How KiCad 10 joins things, measured with kicad-cli:

- wire ends on one point join; an end on the middle of another wire only under a junction;
- a pin joins where a wire ends, or under a junction; pins on one point join;
- a label joins every wire that passes its point, and a pin there;
- labels of one name on a sheet join, and a power symbol joins its value everywhere.
"""

import os
import re
import shutil
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

import sexpdata
from commands.schematic_legibility import at_of, display_text, find, first, lib_bbox, place_box
from commands.wire_dragger import WireDragger
from utils.kicad_cli import kicad_cli_not_found_message, resolve_kicad_cli
from utils.kicad_netlist import Netlist, export_netlist_with_reason
from utils.sexpr_format import iter_child_offsets, match_paren
from utils.sheet_tree import instance_paths, project_name, sheet_tree

IU = 10000
Point = Tuple[int, int]
Key = Tuple[str, str]  # (reference, pin number) as in the netlist
_UNIT_RE = re.compile(r"_(\d+)_(\d+)$")
LABELS = ("label", "global_label", "hierarchical_label", "directive_label")


class RequestError(ValueError):
    """The call itself is wrong; nothing was changed."""


def iu(x: float, y: float) -> Point:
    return round(float(x) * IU), round(float(y) * IU)


def mm(value: float) -> str:
    return f"{value / IU:.4f}".rstrip("0").rstrip(".")


def at_text(p: Point) -> str:
    return f"({mm(p[0])}, {mm(p[1])})"


class Pin(NamedTuple):
    symbol: int  # index in Drawing.symbols, or -1 - index in Drawing.sheets
    number: str
    name: str
    other_name: str  # the library's name when an alternate function is selected
    type: str
    at: Point
    outward: int  # 0 right, 1 up, 2 left, 3 down


class Symbol(NamedTuple):
    index: int  # type: ignore[assignment]  # hides tuple.index, which nothing uses here
    item: int
    reference: str
    references: Tuple[str, ...]  # one per use of the sheet
    value: str
    lib_id: str
    power: bool
    unit: int
    pins: Tuple[Pin, ...]
    box: Optional[Tuple[float, float, float, float]]
    core: Optional[Tuple[float, float, float, float]]


class SheetBlock(NamedTuple):
    name: str
    item: int
    box: Tuple[float, float, float, float]
    pins: Tuple[Pin, ...]


class Wire(NamedTuple):
    item: int
    a: Point
    b: Point


class Label(NamedTuple):
    item: int
    kind: str
    name: str
    at: Point


def inside(p: Point, wire: Wire) -> bool:
    """True when *p* lies on the wire, not at an end of it."""
    (x1, y1), (x2, y2) = wire.a, wire.b
    if p == wire.a or p == wire.b:
        return False
    if (x2 - x1) * (p[1] - y1) != (y2 - y1) * (p[0] - x1):
        return False
    return min(x1, x2) <= p[0] <= max(x1, x2) and min(y1, y2) <= p[1] <= max(y1, y2)


class Drawing:
    """What stands on one sheet."""

    def __init__(self, text: str, paths: Iterable[str] = ("/",), project: str = ""):
        self.text = text
        self.data = sexpdata.loads(text)
        self.paths = list(paths)
        self.project = project
        self.libs = {}
        libs = first(self.data, "lib_symbols")
        for definition in find(libs, "symbol") if libs else []:
            self.libs[str(definition[1])] = definition
        self.symbols: List[Symbol] = []
        self.sheets: List[SheetBlock] = []
        self.wires: List[Wire] = []
        self.labels: List[Label] = []
        self.junctions: Dict[Point, int] = {}
        self.no_connects: Dict[Point, int] = {}
        self.other_wires: List[Wire] = []  # buses and bus entries
        for index, item in enumerate(self.data):
            if isinstance(item, list) and item and isinstance(item[0], sexpdata.Symbol):
                self._read(index, str(item[0]), item)
        self._groups()

    # -- reading -----------------------------------------------------------

    def _read(self, index: int, tag: str, item: list) -> None:
        if tag in ("wire", "bus"):
            points = first(item, "pts")
            xy = [iu(p[1], p[2]) for p in find(points, "xy")] if points else []
            into = self.wires if tag == "wire" else self.other_wires
            into.extend(Wire(index, a, b) for a, b in zip(xy, xy[1:]))
        elif tag == "bus_entry":
            x, y, _ = at_of(item)
            size = first(item, "size")
            w, h = (float(size[1]), float(size[2])) if size else (0.0, 0.0)
            self.other_wires.append(Wire(index, iu(x, y), iu(x + w, y + h)))
        elif tag == "junction":
            self.junctions[iu(*at_of(item)[:2])] = index
        elif tag == "no_connect":
            self.no_connects[iu(*at_of(item)[:2])] = index
        elif tag in LABELS:
            self.labels.append(Label(index, tag, str(item[1]), iu(*at_of(item)[:2])))
        elif tag == "symbol":
            self._read_symbol(index, item)
        elif tag == "sheet":
            self._read_sheet(index, item)

    def _references(self, item: list, fallback: str) -> Tuple[str, ...]:
        by_path: Dict[str, str] = {}
        instances = first(item, "instances")
        for project in find(instances, "project") if instances else []:
            own = str(project[1]) == self.project
            for entry in find(project, "path"):
                reference = first(entry, "reference")
                if reference and (own or str(entry[1]) not in by_path):
                    by_path[str(entry[1])] = str(reference[1])
        return tuple(by_path.get(path, fallback) for path in self.paths)

    def _read_symbol(self, index: int, item: list) -> None:
        name = first(item, "lib_name") or first(item, "lib_id")
        lib_id = first(item, "lib_id")
        if name is None or lib_id is None:
            return
        x, y, rotation = at_of(item)
        mirrored = first(item, "mirror")
        axis = str(mirrored[1]) if mirrored else ""
        unit = int(first(item, "unit")[1]) if first(item, "unit") else 1
        style_of = first(item, "body_style") or first(item, "convert")
        style = int(style_of[1]) if style_of else 1
        fields = {str(p[1]): str(p[2]) for p in find(item, "property")}
        references = self._references(item, fields.get("Reference", ""))
        definition = self.libs.get(str(name[1]))
        number = len(self.symbols)
        pins: List[Pin] = []
        box = core = None
        if definition is not None:
            chosen = {str(p[1]): first(p, "alternate") for p in find(item, "pin")}
            for pin in self._library_pins(definition, unit, style):
                px, py, angle = at_of(pin)
                turn = (rotation, axis == "x", axis == "y")
                tip = WireDragger.pin_world_xy(px, py, x, y, *turn)
                dx, dy = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}.get(
                    int(round(angle)) % 360, (1, 0)
                )
                towards = WireDragger.pin_world_xy(px + dx, py + dy, x, y, *turn)
                ox, oy = tip[0] - towards[0], tip[1] - towards[1]
                outward = (0 if ox > 0 else 2) if abs(ox) > abs(oy) else (3 if oy > 0 else 1)
                no = str(first(pin, "number")[1])
                named = display_text(str(first(pin, "name")[1]))
                other = chosen.get(no)
                called = display_text(str(other[1])) if other else named
                pins.append(Pin(number, no, called, named, str(pin[1]), iu(*tip), outward))
            for with_pins in (True, False):
                local = lib_bbox(definition, unit, pins=with_pins)
                placed = place_box(local, x, y, rotation, axis or None) if local else None
                if with_pins:
                    box = placed
                else:
                    core = placed
        self.symbols.append(
            Symbol(
                number,
                index,
                references[0] if references else fields.get("Reference", ""),
                references,
                fields.get("Value", ""),
                str(lib_id[1]),
                definition is not None and first(definition, "power") is not None,
                unit,
                tuple(pins),
                box,
                core,
            )
        )

    @staticmethod
    def _library_pins(definition: list, unit: int, style: int) -> List[list]:
        found = list(find(definition, "pin"))
        for part in find(definition, "symbol"):
            m = _UNIT_RE.search(str(part[1]))
            if m and (int(m.group(1)) not in (0, unit) or int(m.group(2)) not in (0, style)):
                continue
            found += find(part, "pin")
        return found

    def _read_sheet(self, index: int, item: list) -> None:
        x, y, _ = at_of(item)
        size = first(item, "size")
        w, h = float(size[1]), float(size[2])
        fields = {str(p[1]): str(p[2]) for p in find(item, "property")}
        name = fields.get("Sheetname") or fields.get("Sheet name") or "sheet"
        me = -1 - len(self.sheets)
        pins = []
        for pin in find(item, "pin"):
            px, py, _angle = at_of(pin)
            sides = {
                0: abs(px - (x + w)),
                2: abs(px - x),
                1: abs(py - y),
                3: abs(py - (y + h)),
            }
            outward = min(sides, key=lambda d: sides[d])
            text = display_text(str(pin[1]))
            pins.append(Pin(me, text, text, text, "sheet", iu(px, py), outward))
        self.sheets.append(SheetBlock(name, index, (x, y, x + w, y + h), tuple(pins)))

    # -- what the drawing joins ---------------------------------------------

    def all_pins(self) -> List[Pin]:
        owners: List[Any] = [*self.symbols, *self.sheets]
        return [pin for owner in owners for pin in owner.pins]

    def _groups(self) -> None:
        """Number the connected pieces of the drawing; names are not followed."""
        parent: Dict[Any, Any] = {}

        def root(a: Any) -> Any:
            parent.setdefault(a, a)
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def join(a: Any, b: Any) -> None:
            parent[root(a)] = root(b)

        by_x: Dict[int, List[int]] = defaultdict(list)
        by_y: Dict[int, List[int]] = defaultdict(list)
        slanted = []
        for i, wire in enumerate(self.wires):
            join(("wire", i), ("at", wire.a))
            join(("wire", i), ("at", wire.b))
            if wire.a[0] == wire.b[0]:
                by_x[wire.a[0]].append(i)
            elif wire.a[1] == wire.b[1]:
                by_y[wire.a[1]].append(i)
            else:
                slanted.append(i)

        def through(p: Point) -> List[int]:
            near = by_x.get(p[0], []) + by_y.get(p[1], []) + slanted
            return [i for i in near if inside(p, self.wires[i])]

        self.through = through
        for p in [*self.junctions, *(label.at for label in self.labels)]:
            for i in through(p):
                join(("wire", i), ("at", p))
        # A label's group is its point's; a pin's too.
        self._root = root

    def group_of(self, p: Point) -> Any:
        """The piece of the drawing that is joined at *p*."""
        return self._root(("at", p))

    def group_of_wire(self, index: int) -> Any:
        return self._root(("wire", index))

    # -- names --------------------------------------------------------------

    def title(self, pin: Pin, use: int = 0) -> str:
        """``U1.4 SDA``-style name without the net: ``U1.4``, ``Power.USB_D+``."""
        if pin.symbol < 0:
            return f"{self.sheets[-1 - pin.symbol].name}.{pin.number}"
        symbol = self.symbols[pin.symbol]
        return f"{symbol.references[use] if symbol.references else symbol.reference}.{pin.number}"

    def keys(self, pin: Pin) -> List[Key]:
        """The pin in KiCad's netlist, once per use of the sheet; [] for a power symbol."""
        if pin.symbol < 0:
            return []
        symbol = self.symbols[pin.symbol]
        if symbol.power or symbol.reference.startswith("#"):
            return []
        return [(reference, pin.number) for reference in symbol.references]


def split_pin(text: str) -> Tuple[str, str]:
    m = re.match(r"\s*([^./\s]+)[./](.+?)\s*$", str(text))
    if not m:
        raise RequestError(
            f'"{text}" is not a pin; write "REF.PIN", for example "U2.3" or "U2.VIN"'
        )
    return m.group(1), m.group(2)


def match_pins(wanted: str, pins: Iterable[Any]) -> List[Any]:
    """Pins with this number, else with this name (all of them), else one of its functions."""
    pins = list(pins)
    plain = display_text(wanted)
    tests = [
        lambda p: p.number == wanted,
        lambda p: plain in (p.name, p.other_name),
        lambda p: p.number.lower() == plain.lower(),
        lambda p: plain.lower() in (p.name.lower(), p.other_name.lower()),
    ]
    for test in tests:
        hits = [p for p in pins if test(p)]
        if hits:
            return hits
    parts = [p for p in pins if plain.lower() in re.split(r"[/,]", p.name.lower())]
    return parts if len({p.name for p in parts}) == 1 else []


def pin_list(pins: Iterable[Any]) -> str:
    seen: Dict[str, None] = {}
    for p in pins:
        seen[p.number if p.name in ("", "~", p.number) else f"{p.number} {p.name}"] = None
    return ", ".join(seen)


class Project:
    """The sheets around one sheet, and KiCad's netlist of them."""

    def __init__(self, sheet: Path):
        self.sheet = Path(sheet)
        self.root, self.paths = instance_paths(self.sheet)
        self.top = self.root or self.sheet
        self.name = project_name(self.sheet)

    def files(self) -> List[Path]:
        found = {Path(p).resolve() for p in sheet_tree(self.top)} | {self.sheet.resolve()}
        found |= {p.resolve() for p in self.top.parent.glob("*.kicad_pro")}
        return sorted(found)

    def netlist(self) -> Netlist:
        """KiCad's netlist of the whole project. RuntimeError says why there is none."""
        return kicad_netlist(self.top)


def kicad_netlist(top: Path) -> Netlist:
    cli = resolve_kicad_cli()
    if not cli:
        raise RuntimeError(kicad_cli_not_found_message())
    result, reason = export_netlist_with_reason(cli, str(top))
    if result is None:
        raise RuntimeError(reason)
    return result


class Shadow:
    """A copy of the project's sheets, where a change is tried before it is made."""

    def __init__(self, project: Project):
        files = project.files()
        base = Path(os.path.commonpath([str(f.parent) for f in files]))
        self.folder = Path(tempfile.mkdtemp(prefix="kicad-wiring-"))
        for f in files:
            copy = self.folder / f.relative_to(base)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, copy)
        self.sheet = self.folder / project.sheet.resolve().relative_to(base)
        self.top = self.folder / project.top.resolve().relative_to(base)

    def __enter__(self) -> "Shadow":
        return self

    def __exit__(self, *_exc: Any) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def nets_of(netlist: Netlist) -> Dict[str, Set[Key]]:
    nets: Dict[str, Set[Key]] = defaultdict(set)
    for key, name in netlist.pad_nets.items():
        nets[name].add(key)
    return dict(nets)


def cut_items(text: str, items: Set[int]) -> str:
    """*text* without some of its top-level items (indices as in ``Drawing.data``)."""
    if not items:
        return text
    spans = []
    lists = [i for i, item in enumerate(sexpdata.loads(text)) if isinstance(item, list)]
    for index, offset in zip(lists, iter_child_offsets(text)):
        if index in items:
            end = match_paren(text, offset) + 1
            line = text.rfind("\n", 0, offset) + 1
            if not text[line:offset].strip() and text[end : end + 1] == "\n":
                spans.append((line, end + 1))
            else:
                spans.append((offset, end))
    for start, end in reversed(spans):
        text = text[:start] + text[end:]
    return text
