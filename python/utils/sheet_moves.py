"""Move parts or sheet pins on a sheet and keep every connection.

What hangs only on moved pins moves with them as it is drawn. Where a moved pin is
connected to something that stays, the wire between the two is taken out and laid
again: dragged at its corner if that is clean, else by ``wire_router``. The new wire
has no diagonal and touches no foreign pin or wire; if there is no such way,
``Blocked`` says what is in the way and nothing is changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from utils.sheet_model import (
    GRID,
    LABEL_KINDS,
    Box,
    Edge,
    Edits,
    Island,
    Item,
    Pin,
    Point,
    Sheet,
    fix_junctions,
    on_segment,
    prune,
    show,
    wire_block,
    wire_edges,
)
from utils.wire_router import Segment, Space, _inside, _overlap, segments_of, simplify

STAY: Point = (0, 0)
_CARRIED = LABEL_KINDS + ("no_connect", "netclass_flag", "junction")


class Blocked(Exception):
    """The edit is not possible; the text says what is in the way."""


def _plus(p: Point, by: Point) -> Point:
    return p[0] + by[0], p[1] + by[1]


@dataclass(eq=False)
class _Piece:
    """A connected part of one net that moves as it is drawn."""

    by: Point
    points: Set[Point]  # where its pins, labels and wire ends are, before the move
    edges: List[Edge] = field(default_factory=list)
    cut: Set[Point] = field(default_factory=set)  # where the removed wire was attached

    def moved_points(self) -> Set[Point]:
        return {_plus(p, self.by) for p in self.points}

    def moved_segments(self) -> List[Segment]:
        return [(_plus(e.a, self.by), _plus(e.b, self.by)) for e in self.edges]


@dataclass(eq=False)
class _Net:
    """One island and what becomes of it."""

    island: Island
    pieces: List[_Piece]
    edges: List[Edge]
    removed: List[Edge]
    pins: Dict[Pin, Point]
    #: labels and marks, with the shift of the piece that carries them
    carried: Dict[Item, Point]
    routes: List[List[Point]] = field(default_factory=list)


@dataclass
class MoveResult:
    text: str
    moved_wires: int = 0
    rerouted: int = 0
    added: int = 0
    labels: int = 0
    marks: int = 0
    power: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def _components(points: Iterable[Point], edges: List[Edge]) -> List[Tuple[Set[Point], List[Edge]]]:
    parent: Dict[Point, Point] = {p: p for p in points}
    for e in edges:
        parent.setdefault(e.a, e.a)
        parent.setdefault(e.b, e.b)

    def find(p: Point) -> Point:
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    for e in edges:
        parent[find(e.a)] = find(e.b)
    groups: Dict[Point, Tuple[Set[Point], List[Edge]]] = {}
    for p in list(parent):
        groups.setdefault(find(p), (set(), []))[0].add(p)
    for e in edges:
        groups[find(e.a)][1].append(e)
    return list(groups.values())


class Mover:
    """Plans one move of *items* (symbols) and single *pins* (of a sheet block).

    *redrawn* gives a sheet block its new text and frame; its pins move by *pins*.
    """

    def __init__(
        self,
        sheet: Sheet,
        items: Dict[Item, Point],
        pins: Optional[Dict[Pin, Point]] = None,
        redrawn: Optional[Dict[Item, Tuple[str, Box]]] = None,
    ) -> None:
        self.sheet = sheet
        self.items = dict(items)
        self.redrawn = redrawn or {}
        self.pin_by: Dict[Pin, Point] = {p: by for i, by in items.items() for p in i.pins}
        self.pin_by.update(pins or {})
        self.loose: Set[int] = set()  # islands whose own wires are laid again as well
        every = sheet.islands()
        self.islands = [i for i in every if self._is_moving(i)]
        self.others = [i for i in every if not self._is_moving(i)]
        self.also: Dict[Item, Point] = {}  # power symbols that go along

    def _is_moving(self, island: Island) -> bool:
        return any(self.pin_by.get(p, STAY) != STAY for p in island.pins)

    # -- taking a net apart ----------------------------------------------------

    def _split(self, number: int, island: Island) -> _Net:
        by_pin = {p: self.pin_by[p] for p in island.pins if p in self.pin_by}
        anchors = [p for p in island.pins if (p.is_part or p.is_sheet_pin) and p not in by_pin]
        shifts = set(by_pin.values()) | ({STAY} if anchors else set())
        edges = wire_edges(island)
        soft = [i for i in island.items if i.kind in _CARRIED]
        named = [i for i in soft if i.kind != "junction"]
        power = [p for p in island.pins if p not in by_pin and p not in anchors]
        loose = number in self.loose
        if len(shifts) == 1 and not loose:
            by = shifts.pop()
            points = {p.at for p in island.pins} | {i.at for i in soft}
            points |= {q for e in edges for q in (e.a, e.b)}
            for p in power:
                self.also[p.owner] = by
            carried = {i: by for i in soft + island.of("bus", "bus_entry")}
            piece = _Piece(by, points, edges)
            return _Net(island, [piece], edges, [], {p: by for p in island.pins}, carried)
        if island.has_bus:
            raise Blocked("a bus is attached to " + ", ".join(str(p) for p in by_pin))

        moved_at = {p.at: by for p, by in by_pin.items() if by != STAY}
        base = STAY if STAY in shifts else self._largest(by_pin)
        groups: Dict[Point, Set[Point]] = {base: {p.at for p in anchors}}
        for p, by in by_pin.items():
            groups.setdefault(by, set()).add(p.at)
        # Labels, marks and power symbols right on a moved pin go with it; the others
        # stay with what stays.
        for q in [i.at for i in named] + [p.at for p in power]:
            if q not in moved_at:
                groups[base].add(q)
        if not loose:
            degree: Dict[Point, int] = {}
            for e in edges:
                for q in (e.a, e.b):
                    degree[q] = degree.get(q, 0) + 1
            taken = {q for g in groups.values() for q in g}
            groups[base] |= {q for q, n in degree.items() if n == 1 and q not in taken}

        left = edges
        pieces: List[_Piece] = []
        for by in sorted(groups, key=lambda b: (b != base, -len(groups[b]), b)):
            hull = [] if loose and by != STAY else prune(left, groups[by])
            chosen = set(hull)
            left = [e for e in left if e not in chosen]
            for points, own in _components(groups[by], hull):
                pieces.append(_Piece(by, points, own))
        for piece in pieces:
            others = {q for o in pieces if o is not piece for q in o.points}
            loose_ends = {q for e in left for q in (e.a, e.b)}
            piece.cut = piece.points & (loose_ends | others)

        carried = {i: moved_at.get(i.at, base) for i in named}
        for i in soft:
            if i.kind == "junction":
                home = next((c for c in pieces if i.at in c.points), None)
                carried[i] = home.by if home else base
        pins = dict(by_pin)
        pins.update({p: STAY for p in anchors})
        for p in power:
            pins[p] = moved_at.get(p.at, base)
            if pins[p] != STAY:
                self.also[p.owner] = pins[p]
        return _Net(island, pieces, edges, left, pins, carried)

    @staticmethod
    def _largest(by_pin: Dict[Pin, Point]) -> Point:
        count: Dict[Point, int] = {}
        for by in by_pin.values():
            count[by] = count.get(by, 0) + 1
        return max(sorted(count), key=lambda b: count[b])

    # -- the sheet after the move ------------------------------------------------

    def _space(self, nets: List[_Net]) -> Space:
        space = Space()
        for island in self.others:
            for w in island.of("wire", "bus", "bus_entry"):
                space.add_wire(w.points[0], w.points[-1], island)
            for i in island.of(*_CARRIED):
                space.add_point(i.at, island)
            for p in island.pins:
                space.add_pin(p, island)
        shifts: Dict[Item, Point] = {**self.items, **self.also}
        for net in nets:
            shifts.update(net.carried)
            for piece in net.pieces:
                for a, b in piece.moved_segments():
                    space.add_wire(a, b, net.island)
            for item, by in net.carried.items():
                for q in item.points:
                    space.add_point(_plus(q, by), net.island)
            for pin, by in net.pins.items():
                space.add_pin(pin, net.island, by)
        for item in self.sheet.items:
            by = shifts.get(item, STAY)
            if item in self.redrawn:
                space.bodies.append((self.redrawn[item][1], item))
            elif item.box and not item.is_power:
                space.bodies.append((_moved_box(item.box, by), item))
            space.texts += [_moved_box(t, by) for t in item.texts]
        return space

    # -- connecting the pieces again ---------------------------------------------

    def _connect(self, net: _Net, space: Space) -> None:
        old = [(e.a, e.b) for e in net.removed]
        outward = {_plus(p.at, by): p.out for p, by in net.pins.items()}
        done = [net.pieces[0]]
        waiting = net.pieces[1:]
        while waiting:
            tree = {q for piece in done for q in piece.moved_points()}
            waiting.sort(key=lambda c: min(_far(a, b) for a in c.moved_points() for b in tree))
            piece = waiting.pop(0)
            mine = piece.moved_points()
            wires = [s for p in done for s in p.moved_segments()]
            wires += [s for path in net.routes for s in segments_of(path)]
            if mine & tree or any(on_segment(q, a, b) for q in mine for a, b in wires):
                done.append(piece)
                continue
            path = None
            if len(done) == 1 and not net.routes:
                path = self._dragged(net, piece, done[0], space)
            if path is None:
                path = space.route(
                    net.island,
                    self._ways_out([piece], []),
                    self._ways_out(done, net.routes),
                    old,
                    outward,
                )
            if path is None:
                raise Blocked(self._no_way(net, piece))
            net.routes.append(path)
            for a, b in segments_of(path):
                space.add_wire(a, b, net.island)
            done.append(piece)

    @staticmethod
    def _ways_out(pieces: List[_Piece], routes: List[List[Point]]) -> Dict[Point, float]:
        """Where a wire may join these pieces, and what that costs in looks."""
        ways: Dict[Point, float] = {}
        for piece in pieces:
            for a, b in piece.moved_segments():
                for q in _grid_between(a, b):
                    ways.setdefault(q, 4.0)
            for q in piece.moved_points():
                ways[q] = min(ways.get(q, 9.0), 3.0)
            for q in piece.cut:
                ways[_plus(q, piece.by)] = 0.0
            if len(piece.points) == 1:
                ways[_plus(next(iter(piece.points)), piece.by)] = 0.0
        for path in routes:
            for a, b in segments_of(path):
                for q in _grid_between(a, b):
                    ways.setdefault(q, 4.0)
        return ways

    def _dragged(
        self, net: _Net, piece: _Piece, base: _Piece, space: Space
    ) -> Optional[List[Point]]:
        """The old way with its first corner pulled along, if that is clean and short."""
        way = _old_way(net.removed, piece, base)
        if way is None or len(way) < 2:
            return None
        dx, dy = piece.by[0] - base.by[0], piece.by[1] - base.by[1]
        path = [_plus(q, base.by) for q in way]
        was = space.cost(path)
        path[0] = _plus(way[0], piece.by)
        if len(way) > 2:
            flat = way[0][1] == way[1][1]
            path[1] = (path[1][0], path[1][1] + dy) if flat else (path[1][0] + dx, path[1][1])
        path = simplify(path)
        legs = segments_of(path)
        if not legs or any(a[0] != b[0] and a[1] != b[1] for a, b in legs):
            return None
        if any(_overlap(a, b, c, d) for (a, b), (c, d) in zip(legs, legs[1:])):
            return None  # it would run back over itself
        own = base.moved_segments() + piece.moved_segments()
        if any(_overlap(a, b, c, d) for a, b in legs for c, d in own):
            return None
        if space.blockers(path, net.island):
            return None
        if max(abs(dx), abs(dy)) < GRID:
            return path  # a snap to the grid: keep the drawing
        return path if space.cost(path) <= was + 12 else None

    def _no_way(self, net: _Net, piece: _Piece) -> str:
        spots = piece.moved_points()
        pins = [str(p) for p, by in net.pins.items() if _plus(p.at, by) in spots]
        goals = [str(p) for p in net.pins if str(p) not in pins]
        spot = min(spots)
        near = [
            f"{p} {show(_plus(p.at, self.pin_by.get(p, STAY)))}"
            for island in self.others + self.islands
            if island is not net.island
            for p in island.pins
            if _far(_plus(p.at, self.pin_by.get(p, STAY)), spot) <= 4 * GRID
        ]
        what = ", ".join(pins[:3]) or "the wire"
        goal = ", ".join(goals[:3]) or "the rest of its net"
        close = f" Close to it: {', '.join(near[:6])}." if near else ""
        return (
            f"no clean way for a wire from {what} at {show(spot)} to {goal}.{close} "
            "Choose a position with more free space around the pins"
        )

    # -- the whole plan ------------------------------------------------------------

    def plan(self) -> MoveResult:
        while True:
            self.also = {}
            nets = [self._split(n, i) for n, i in enumerate(self.islands)]
            clash = self._clashes(nets, self._space(nets))
            if not clash:
                break
            again = {n for n, _ in clash if self._can_loosen(n, nets[n])}
            if any(n not in again for n, _ in clash):
                raise Blocked("; ".join(dict.fromkeys(t for n, t in clash if n not in again)))
            self.loose |= again
        order = sorted(nets, key=self._reach)
        for _ in range(6):
            space = self._space(nets)
            for net in nets:
                net.routes = []
            reason: Optional[Blocked] = None
            for net in order:
                try:
                    self._connect(net, space)
                except Blocked as e:
                    reason, failed = e, net
                    break
            if reason is None:
                return self._written(nets, space)
            if order[0] is failed:
                raise reason
            order.remove(failed)
            order.insert(0, failed)
        raise reason or Blocked("no way found")

    @staticmethod
    def _reach(net: _Net) -> int:
        points = [q for piece in net.pieces for q in piece.moved_points()]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        return max(xs) - min(xs) + max(ys) - min(ys)

    def _can_loosen(self, number: int, net: _Net) -> bool:
        if number in self.loose or net.island.has_bus:
            return False
        if not any(piece.edges for piece in net.pieces if piece.by != STAY):
            return False
        at_pins = {p.at for p in net.pins}
        return all(i.at in at_pins for i in net.carried if i.kind != "junction")

    def _clashes(self, nets: List[_Net], space: Space) -> List[Tuple[int, str]]:
        """Foreign contacts of the moved pieces at their new place."""
        found: List[Tuple[int, str]] = []
        for number, net in enumerate(nets):
            moved = [(str(p), _plus(p.at, by)) for p, by in net.pins.items() if by != STAY]
            moved += [
                (str(i), _plus(i.at, by))
                for i, by in net.carried.items()
                if by != STAY and i.kind != "junction"
            ]
            for name, q in moved:
                contact = self._at(q, net.island, space)
                if contact:
                    found.append((number, f"{name} would land on {contact} at {show(q)}"))
            for piece in net.pieces:
                if piece.by == STAY:
                    continue
                for a, b in piece.moved_segments():
                    for blocker in space.blockers([a, b], net.island):
                        text = self._name(blocker, net.island, space)
                        found.append((number, f"wire {show(a)}-{show(b)} would touch {text}"))
        return found

    def _at(self, q: Point, own: Island, space: Space) -> str:
        if space.points.get(q, set()) - {own}:
            return self._name(f"point:{q[0]},{q[1]}", own, space)
        for a, b, net in space.segments:
            if net is not own and on_segment(q, a, b):
                return f"wire {show(a)}-{show(b)} of {net_name(net)}"
        return ""

    def _name(self, blocker: str, own: Island, space: Space) -> str:
        kind, _, numbers = blocker.partition(":")
        values = [int(v) for v in numbers.split(",")]
        if kind == "wire":
            a, b = (values[0], values[1]), (values[2], values[3])
            net = next((n for c, d, n in space.segments if (c, d) == (a, b) and n is not own), None)
            return f"wire {show(a)}-{show(b)} of {net_name(net)}"
        q = (values[0], values[1])
        for island in space.points.get(q, set()) - {own}:
            if isinstance(island, Island):
                for p in island.pins:
                    if _plus(p.at, self.pin_by.get(p, STAY)) == q:
                        return str(p) if p.is_sheet_pin else f"pin {p}"
            return f"{net_name(island)} at {show(q)}"
        return show(q)

    def _written(self, nets: List[_Net], space: Space) -> MoveResult:
        edits = Edits(self.sheet)
        result = MoveResult("")
        for item, by in {**self.also, **self.items}.items():
            edits.shift(item, *by)
            if item in self.also and item not in self.items:
                result.power.append(f"{item.value} ({item.name})")
        for item, (text, _box) in self.redrawn.items():
            edits.replace(item, text)
        touched: Set[Point] = set()
        for net in nets:
            shifts = {e: piece.by for piece in net.pieces for e in piece.edges}
            edits.place_edges(net.edges, shifts)
            result.moved_wires += len({e.wire.start for e, by in shifts.items() if by != STAY})
            for item, by in net.carried.items():
                edits.shift(item, *by)
                if by != STAY and item.kind in LABEL_KINDS:
                    result.labels += 1
                elif by != STAY and item.kind == "no_connect":
                    result.marks += 1
                if item.kind == "junction":
                    touched.add(_plus(item.at, by))
            template = net.island.wires[0].text if net.island.wires else None
            for path in net.routes:
                for a, b in segments_of(path):
                    edits.insert(wire_block(a, b, template))
                    touched |= set(space.points_on(a, b)) - {
                        q for q in space.points_on(a, b) if net.island not in space.points[q]
                    }
                    for box, body in space.bodies:
                        if _inside(a, b, box):
                            result.notes.append(
                                f"a wire of {net_name(net.island)} runs through {body.name}"
                            )
            if net.removed:
                result.rerouted += len(net.routes)
            else:
                result.added += len(net.routes)
            for piece in net.pieces:
                touched |= piece.moved_points()
        for item, by in self.items.items():
            if by == STAY or item.is_power or not item.box:
                continue
            mine = _moved_box(item.box, by)
            for box, other in space.bodies:
                if other is not item and other not in self.items and boxes_overlap(mine, box):
                    result.notes.append(f"{item.name} now overlaps {other.name}")
        result.notes = list(dict.fromkeys(result.notes))
        result.text = fix_junctions(edits.apply(), touched)
        return result


def boxes_overlap(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _moved_box(box: Box, by: Point) -> Box:
    return box[0] + by[0], box[1] + by[1], box[2] + by[0], box[3] + by[1]


def _far(a: Point, b: Point) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _grid_between(a: Point, b: Point) -> List[Point]:
    """The grid points on a segment, and its ends."""
    inner: List[Point] = []
    if a[1] == b[1]:
        low, high = min(a[0], b[0]), max(a[0], b[0])
        inner = [(x, a[1]) for x in range(-(-low // GRID) * GRID, high + 1, GRID)]
    elif a[0] == b[0]:
        low, high = min(a[1], b[1]), max(a[1], b[1])
        inner = [(a[0], y) for y in range(-(-low // GRID) * GRID, high + 1, GRID)]
    return [a, *inner, b]


def _old_way(removed: List[Edge], piece: _Piece, base: _Piece) -> Optional[List[Point]]:
    """The corners of the removed wire from *piece* to *base*, if it is one plain path."""
    if len(piece.cut) != 1:
        return None
    path = [next(iter(piece.cut))]
    left = list(removed)
    while True:
        nexts = [e for e in left if path[-1] in (e.a, e.b)]
        if len(nexts) != 1:
            return None
        left.remove(nexts[0])
        path.append(nexts[0].b if nexts[0].a == path[-1] else nexts[0].a)
        if path[-1] in base.points:
            return simplify(path)


def net_name(island: object) -> str:
    """A net as a reader knows it: its label, its power symbol, or its pins."""
    if not isinstance(island, Island):
        return "another net"
    names = [i.name for i in island.labels] + [s.value for s in island.power if s.names_net]
    if names:
        return f'net "{names[0]}"'
    pins = [str(p) for p in island.pins if p.is_part or p.is_sheet_pin]
    if pins:
        more = f" and {len(pins) - 2} more" if len(pins) > 2 else ""
        return "the net of " + ", ".join(pins[:2]) + more
    return "a wire without a pin"


def same_connections(before: Sheet, after: Sheet) -> bool:
    """The sheet's own wires join the same pins: a check that needs no KiCad."""

    def groups(sheet: Sheet) -> Set[FrozenSet[Tuple[str, str, str]]]:
        return {
            frozenset((p.owner.uuid, p.number, p.name) for p in i.pins)
            for i in sheet.islands()
            if len(i.pins) > 1
        }

    return groups(before) == groups(after)
