"""Drawing and deleting wires: one or many in one write, and what they connect.

A wire end counts as connected when it stands on anything KiCad joins it to: a
pin, power symbols included, a label, a hierarchical label, a sheet pin, another
wire, a junction or a bus entry. Looking at pins alone called every wire to a
sheet pin "floating", and callers learned to ignore the warning.
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

import sexpdata
from commands.placed_parts import PlacedPart, read_parts
from commands.schematic_analysis import (
    _at_point,
    _bus_entry_points,
    _iu_strictly_inside,
    _junction_points,
    _load_sexp,
    _parse_wires,
    _to_iu,
    open_pin_warnings,
    open_pins_on_wires,
)
from commands.wire_connectivity import _build_adjacency, _parse_wires_sexp
from commands.wire_manager import WireManager, _wire_points
from sexpdata import Symbol
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.points import POSITION_SHAPES, xy
from utils.project_netlist import ProjectNets, plain_net_name, project_nets
from utils.sexpr_format import dumps

logger = logging.getLogger("kicad_interface")

Point = List[float]
IU = Tuple[int, int]

_LABELS = {
    Symbol("label"): "label",
    Symbol("global_label"): "global label",
    Symbol("hierarchical_label"): "hierarchical label",
}


@dataclass
class Sheet:
    """What a wire end can stand on."""

    parts: List[PlacedPart]
    #: Labels and sheet pins: where, and what to call them.
    names: List[Tuple[Point, str]]
    #: Junctions and bus entries.
    others: Set[IU]
    wires: List[Tuple[IU, IU]] = field(default_factory=list)

    @classmethod
    def read(cls, path: Path) -> "Sheet":
        sexp = _load_sexp(path)
        names: List[Tuple[Point, str]] = []
        for item in sexp:
            if not isinstance(item, list) or len(item) < 2:
                continue
            if item[0] in _LABELS:
                cls._name(names, item, f"{_LABELS[item[0]]} {plain_net_name(str(item[1]))}")
            elif item[0] == Symbol("sheet"):
                for sub in item:
                    if isinstance(sub, list) and sub[:1] == [Symbol("pin")]:
                        cls._name(names, sub, f"sheet pin {plain_net_name(str(sub[1]))}")
        return cls(
            parts=read_parts(sexp),
            names=names,
            others=_junction_points(sexp) | _bus_entry_points(sexp),
            wires=[(_to_iu(*w["start"]), _to_iu(*w["end"])) for w in _parse_wires(sexp)],
        )

    @staticmethod
    def _name(names: List[Tuple[Point, str]], item: list, text: str) -> None:
        if _at_point(item):
            at = next(s for s in item if isinstance(s, list) and s[:1] == [Symbol("at")])
            names.append(([at[1], at[2]], text))

    def pins(self) -> List[Tuple[Point, str]]:
        """Every pin as ``([x, y], "U1/3")``."""
        return [([q.x, q.y], f"{p.reference}/{q.number}") for p in self.parts for q in p.pins]

    def at(self, point: Point) -> str:
        """What stands at *point*, in words; '' when nothing does."""
        here = _to_iu(*point)
        pins = [
            f"{p.reference}.{q.number}" + (f" {q.name}" if q.name and q.name != q.number else "")
            for p in self.parts
            for q in p.pins
            if q.point == here
        ]
        found = pins + [text for at, text in self.names if _to_iu(*at) == here]
        return " and ".join(found)

    def on_wire(self, point: Point) -> bool:
        here = _to_iu(*point)
        return here in self.others or any(
            here in wire or _iu_strictly_inside(here, wire) for wire in self.wires
        )


def _nearest(point: Point, targets: Sequence[Tuple[Point, str]]) -> Optional[Tuple[float, int]]:
    """``(distance, index)`` of the target closest to *point*."""
    distances = [
        (((point[0] - at[0]) ** 2 + (point[1] - at[1]) ** 2) ** 0.5, i)
        for i, (at, _name) in enumerate(targets)
    ]
    return min(distances) if distances else None


def _keep_straight(points: List[Point], index: int, was: Point, sheet: Sheet) -> None:
    """After an end moved onto its pin, moves the next corner along with it.

    Otherwise a horizontal piece whose end moved 0.3 mm down becomes a slanted
    one. A corner that stands on something is left alone.
    """
    if len(points) < 3:
        return
    corner = 1 if index == 0 else len(points) - 2
    beyond = 2 if index == 0 else len(points) - 3
    if sheet.at(points[corner]) or sheet.on_wire(points[corner]):
        return
    for axis in (0, 1):
        other = 1 - axis
        level = _to_iu(*was)[axis] == _to_iu(*points[corner])[axis]
        turns = _to_iu(*points[corner])[other] == _to_iu(*points[beyond])[other]
        if level and turns:
            points[corner][axis] = points[index][axis]


@dataclass
class Wire:
    points: List[Point]
    endpoints: Dict[str, Dict[str, Any]]
    snapped: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _snap_ends(points: List[Point], sheet: Sheet, tolerance: float) -> Wire:
    """Moves each end onto the pin, label or sheet pin within *tolerance* of it."""
    wire = Wire(points, {})
    pins = sheet.pins()
    targets = pins + sheet.names
    for label, index in (("start", 0), ("end", -1)):
        info: Dict[str, Any] = {"position": list(points[index]), "snapped": False}
        wire.endpoints[label] = info
        requested = list(points[index])
        nearest_pin = _nearest(requested, pins)
        if nearest_pin:
            distance, i = nearest_pin
            reference, _, number = pins[i][1].rpartition("/")
            info["nearestPin"] = {
                "reference": reference,
                "pin": number,
                "position": list(pins[i][0]),
            }
            info["nearestPinDistance"] = round(distance, 4)
        nearest = _nearest(requested, targets)
        if nearest is None or nearest[0] > tolerance:
            continue
        # An end that already stands on a wire is where the caller wants it,
        # unless a pin is meant to be exactly there.
        if nearest[0] > 0 and sheet.on_wire(requested):
            continue
        at, name = targets[nearest[1]]
        points[index] = list(at)
        info["position"] = list(at)
        info["snapped"] = True
        if _to_iu(*at) != _to_iu(*requested):
            info["movedFrom"] = requested
        wire.snapped.append(f"{label} snapped to {name} at [{at[0]}, {at[1]}]")
        _keep_straight(points, index, requested, sheet)
    return wire


def _touched(path: Path, wires: Sequence[Wire]) -> List[FrozenSet[IU]]:
    """For each new wire, the points of everything joined to it by wires."""
    all_wires = _parse_wires_sexp(_load_sexp(path))
    adjacency, at_point = _build_adjacency(all_wires)
    groups = []
    for wire in wires:
        todo = [i for p in wire.points for i in at_point.get(_to_iu(*p), ())]
        seen: Set[int] = set()
        while todo:
            i = todo.pop()
            if i not in seen:
                seen.add(i)
                todo.extend(adjacency[i])
        points = {p for i in seen for p in all_wires[i]}
        points |= {p for p, on in at_point.items() if on & seen}
        groups.append(frozenset(points))
    return groups


def _is_named(net: str) -> bool:
    return not net.startswith(("Net-(", "unconnected-("))


def _check_nets(
    path: Path, wires: List[Wire], sheet: Sheet, before: ProjectNets
) -> List[Dict[str, Any]]:
    """KiCad's nets the wires are on now; warns about shorted parts and joined nets."""
    if before.netlist is None:
        return []
    after = project_nets(path)
    if after.netlist is None:
        return []
    at: Dict[IU, List[Tuple[str, str]]] = {}
    for part in sheet.parts:
        for pin in part.pins:
            at.setdefault(pin.point, []).append((part.reference, pin.number))
    nets: Dict[str, Dict[str, Any]] = {}
    for wire, points in zip(wires, _touched(path, wires)):
        for ref_pin in (rp for point in points for rp in at.get(point, [])):
            name = after.net_of(*ref_pin)
            if name is None or name in nets:
                continue
            pins = after.nets[name]
            nets[name] = {"name": name, "pins": [f"{r}.{n}" for r, n in pins]}
            old = {before.net_of(*p) for p in pins}
            joined = sorted(n for n in old if n and _is_named(n))
            if len(joined) > 1:
                wire.warnings.append(
                    f"this joins the nets {' and '.join(joined)} into one; if that is not wanted, "
                    "delete the wire"
                )
            for reference in dict.fromkeys(r for r, _n in pins):
                own = [p for p in after.pin_nets if p[0] == reference]
                if (
                    len(own) == 2
                    and all(p in pins for p in own)
                    and len({before.pin_nets.get(p) for p in own}) > 1
                ):
                    wire.warnings.append(
                        f"{reference} is shorted: both its pins are now on net {name}"
                    )
    return list(nets.values())


def _read_points(value: Any) -> Optional[List[Point]]:
    """A wire's points, repeated ones dropped; None if one of them is no position."""
    if not isinstance(value, (list, tuple)):
        return None
    points: List[Point] = []
    for item in value:
        point = xy(item)
        if point is None:
            return None
        if not points or _to_iu(*points[-1]) != _to_iu(*point):
            points.append(point)
    return points


def add_wires(
    path: Path,
    wires: Any,
    snap: bool = True,
    tolerance: float = 1.0,
    stroke_width: float = 0,
    stroke_type: str = "default",
) -> Dict[str, Any]:
    """Draws every wire of *wires*, a list of point lists, in one write, or none.

    Returns one report per wire in ``wires``: its ``points`` as drawn, what
    ``start`` and ``end`` stand on, and its ``warnings``; and in ``nets`` the nets
    KiCad has the wires on afterwards.
    """
    plans: List[Wire] = []
    sheet = Sheet.read(path)
    for number, value in enumerate(wires, 1):
        points = _read_points(value)
        if points is None or len(points) < 2:
            why = (
                f"every point must be {POSITION_SHAPES}" if points is None else "it needs 2 points"
            )
            return {
                "success": False,
                "message": f"Nothing was drawn. Wire {number}: {why}, "
                "e.g. [[50.8, 50.8], [63.5, 50.8]]",
            }
        if snap:
            plans.append(_snap_ends(points, sheet, tolerance))
        else:
            ends = {"start": points[0], "end": points[-1]}
            plans.append(
                Wire(points, {k: {"position": list(p), "snapped": False} for k, p in ends.items()})
            )

    before = project_nets(path)
    if len(plans) > 1:
        done = WireManager.add_wires(path, [w.points for w in plans], stroke_width, stroke_type)
    elif len(plans[0].points) == 2:
        done = WireManager.add_wire(
            path, plans[0].points[0], plans[0].points[1], stroke_width, stroke_type
        )
    else:
        done = WireManager.add_polyline_wire(
            path, plans[0].points, stroke_width=stroke_width, stroke_type=stroke_type
        )
    if not done:
        return {"success": False, "message": "Failed to add wire; the sheet was not changed"}

    # Wires of one call may end on each other, so the ends are judged together.
    segments = [[(_to_iu(*a), _to_iu(*b)) for a, b in zip(w.points, w.points[1:])] for w in plans]
    passed_over: List[Dict[str, Any]] = []
    for i, wire in enumerate(plans):
        rest = [s for j, own in enumerate(segments) if j != i for s in own]
        around = Sheet(sheet.parts, sheet.names, sheet.others, sheet.wires + rest)
        for label, index in (("start", 0), ("end", -1)):
            info, point = wire.endpoints[label], wire.points[index]
            info["on"] = around.at(point)
            if not info["on"] and around.on_wire(point):
                info["joinsWire"] = True
            elif not info["on"] and snap:
                wire.warnings.append(_floating(label, point, info, tolerance))
            if not snap:
                del info["on"]
        open_pins = open_pins_on_wires(path, waypoints=wire.points)
        passed_over += [p for p in open_pins if p not in passed_over]
        wire.warnings += open_pin_warnings(open_pins)
    nets = _check_nets(path, plans, sheet, before)

    result: Dict[str, Any] = {
        "success": True,
        "wires": [
            {
                "points": w.points,
                "start": w.endpoints["start"],
                "end": w.endpoints["end"],
                "snapped": w.snapped,
                "via": [name for name in map(sheet.at, w.points[1:-1]) if name],
                "warnings": w.warnings,
            }
            for w in plans
        ],
        "nets": nets,
    }
    if before.problem:
        result["netsMissing"] = before.problem
    if passed_over:
        result["pinsPassedOver"] = passed_over
    return result


def _floating(label: str, point: Point, info: Dict[str, Any], tolerance: float) -> str:
    where = f"{label} point [{point[0]}, {point[1]}]"
    pin = info.get("nearestPin")
    if pin is None:
        return f"{where} stands on nothing and is floating: the schematic has no symbol pins"
    return (
        f"{where} stands on nothing and is floating; the nearest pin is "
        f"{pin['reference']}/{pin['pin']} at [{pin['position'][0]}, {pin['position'][1]}], "
        f"{info['nearestPinDistance']:.2f} mm away (snapTolerance {tolerance} mm)"
    )


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


def _run_between(
    segments: List[Tuple[Point, Point]], start: Point, end: Point, tolerance: float
) -> Optional[List[int]]:
    """The segments that make up the straight line from *start* to *end*.

    One segment, or the pieces KiCad made of a straight run at its junctions.
    None unless together they cover exactly the whole length.
    """

    def near(a: Point, b: Point) -> bool:
        return abs(a[0] - b[0]) < tolerance and abs(a[1] - b[1]) < tolerance

    for i, (a, b) in enumerate(segments):
        if (near(a, start) and near(b, end)) or (near(a, end) and near(b, start)):
            return [i]
    length = ((end[0] - start[0]) ** 2 + (end[1] - start[1]) ** 2) ** 0.5
    if length < tolerance:
        return None
    ux, uy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
    pieces = []
    for i, ends in enumerate(segments):
        spans = [(p[0] - start[0]) * ux + (p[1] - start[1]) * uy for p in ends]
        offsets = [abs((p[1] - start[1]) * ux - (p[0] - start[0]) * uy) for p in ends]
        inside = min(spans) > -tolerance and max(spans) < length + tolerance
        if inside and max(offsets) < tolerance and max(spans) - min(spans) > 1e-6:
            pieces.append((min(spans), max(spans), i))
    pieces.sort()
    reached = 0.0
    if not pieces or abs(pieces[0][0]) >= tolerance:
        return None
    for low, high, _i in pieces:
        if low > reached + (tolerance if reached == 0.0 else 1e-3):
            return None
        reached = max(reached, high)
    return [i for _low, _high, i in pieces] if abs(reached - length) < tolerance else None


def delete_wires(
    path: Path, lines: List[Tuple[Point, Point]], tolerance: float = 0.5
) -> Dict[str, Any]:
    """Deletes each straight line of *lines* in one write, or nothing at all.

    Returns ``deleted``, the number of wire segments each line consisted of, or
    ``missed``, the indices of the lines that are not there.
    """
    text, newline = read_text_preserve_newline(path)
    data = sexpdata.loads(text)
    wires = [(i, points) for i, item in enumerate(data) if (points := _wire_points(item))]
    segments = [(list(points[0]), list(points[-1])) for _i, points in wires]
    gone: Set[int] = set()
    deleted: List[int] = []
    missed: List[int] = []
    for number, (start, end) in enumerate(lines):
        run = _run_between(segments, start, end, tolerance)
        if run is None:
            missed.append(number)
        else:
            gone.update(wires[i][0] for i in run)
            deleted.append(len(run))
    if missed:
        return {"success": False, "missed": missed}
    data = [item for i, item in enumerate(data) if i not in gone]
    WireManager.sync_junctions(data)
    write_text_atomic(path, dumps(data), newline)
    return {"success": True, "deleted": deleted}
