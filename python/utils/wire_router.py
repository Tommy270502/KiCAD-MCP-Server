"""Find a way for a wire on a schematic sheet.

``Space`` knows what is on the sheet, each thing with the net (any hashable key) it
belongs to. ``Space.route`` searches the 1.27 mm grid for the best orthogonal path.
Hard rules, never broken: a wire touches no point of another net (pin, wire end,
label, junction, no-connect mark), does not run along a wire of another net, and does
not turn or end on one. Crossing a foreign wire straight is allowed. Bodies, pins and
texts are avoided by cost, so a tight spot still finds a way.
"""

from __future__ import annotations

import heapq
from bisect import bisect_left, bisect_right
from typing import Dict, Hashable, Iterable, List, Optional, Sequence, Set, Tuple

from utils.sheet_model import GRID, Box, Item, Pin, Point, on_segment

Net = Hashable
Segment = Tuple[Point, Point]

BEND = 3.0
CROSSING = 3.0
OVER_PIN = 15.0
IN_BODY = 40.0
ON_TEXT = 2.0
SIDEWAYS = 2.0  # leaving a pin at a right angle to it
OLD_WAY = 0.75  # cost of a step where the net ran before
DIRECTIONS: Tuple[Point, ...] = ((1, 0), (0, 1), (-1, 0), (0, -1))


def simplify(points: Sequence[Point]) -> List[Point]:
    """The corners of a path: no repeats, no points in the middle of a straight run."""
    out: List[Point] = []
    for p in points:
        if out and p == out[-1]:
            continue
        if len(out) > 1:
            a, b = out[-2], out[-1]
            if (a[0] == b[0] == p[0]) or (a[1] == b[1] == p[1]):
                out[-1] = p
                continue
        out.append(p)
    return out


def segments_of(path: Sequence[Point]) -> List[Segment]:
    return list(zip(path, path[1:]))


class Space:
    """Everything on a sheet that a wire must respect."""

    def __init__(self) -> None:
        self.points: Dict[Point, Set[Net]] = {}
        self._rows: Dict[int, List[int]] = {}  # y -> sorted x of points
        self._columns: Dict[int, List[int]] = {}
        self.segments: List[Tuple[Point, Point, Net]] = []
        self.pins: List[Segment] = []  # pin lines, end to body
        self.bodies: List[Tuple[Box, Item]] = []
        self.texts: List[Box] = []

    def add_point(self, p: Point, net: Net) -> None:
        nets = self.points.setdefault(p, set())
        if not nets:
            row, column = self._rows.setdefault(p[1], []), self._columns.setdefault(p[0], [])
            row.insert(bisect_left(row, p[0]), p[0])
            column.insert(bisect_left(column, p[1]), p[1])
        nets.add(net)

    def add_wire(self, a: Point, b: Point, net: Net) -> None:
        self.add_point(a, net)
        self.add_point(b, net)
        self.segments.append((a, b, net))

    def add_pin(self, pin: Pin, net: Net, by: Point = (0, 0)) -> None:
        end = (pin.at[0] + by[0], pin.at[1] + by[1])
        self.add_point(end, net)
        if pin.root != pin.at:
            self.pins.append((end, (pin.root[0] + by[0], pin.root[1] + by[1])))

    # -- tests -----------------------------------------------------------------

    def points_on(self, a: Point, b: Point) -> List[Point]:
        """Known points on an orthogonal segment, ends included."""
        if a[1] == b[1]:
            row = self._rows.get(a[1], [])
            low, high = min(a[0], b[0]), max(a[0], b[0])
            return [(x, a[1]) for x in row[bisect_left(row, low) : bisect_right(row, high)]]
        if a[0] == b[0]:
            column = self._columns.get(a[0], [])
            low, high = min(a[1], b[1]), max(a[1], b[1])
            return [
                (a[0], y) for y in column[bisect_left(column, low) : bisect_right(column, high)]
            ]
        return [p for p in self.points if on_segment(p, a, b)]

    def blockers(self, path: Sequence[Point], net: Net) -> List[str]:
        """What another net has in the way of *path*; empty when it is clean."""
        found: List[str] = []
        for a, b in segments_of(path):
            for p in self.points_on(a, b):
                if self.points[p] - {net}:
                    found.append(f"point:{p[0]},{p[1]}")
            for c, d, other in self.segments:
                if other == net:
                    continue
                if any(on_segment(p, c, d) for p in (a, b)) or _overlap(a, b, c, d):
                    found.append(f"wire:{c[0]},{c[1]},{d[0]},{d[1]}")
        return found

    # -- search ----------------------------------------------------------------

    def cost(self, path: Sequence[Point], old: Iterable[Segment] = ()) -> float:
        """What the search would pay for *path* (foreign contact not included)."""
        total = BEND * max(0, len(path) - 2)
        for a, b in segments_of(path):
            total += self._leg(a, b, list(old))
        return total

    def _leg(self, a: Point, b: Point, old: List[Segment]) -> float:
        length = (abs(a[0] - b[0]) + abs(a[1] - b[1])) / GRID
        total = length
        for box, _item in self.bodies:
            total += IN_BODY * _inside(a, b, box) / GRID
        for box in self.texts:
            total += ON_TEXT * _inside(a, b, box) / GRID
        for c, d in self.pins:
            if _cross(a, b, c, d) or _overlap(a, b, c, d):
                total += OVER_PIN
        for c, d, _net in self.segments:
            if _cross(a, b, c, d):
                total += CROSSING
        return total

    def route(
        self,
        net: Net,
        sources: Dict[Point, float],
        targets: Dict[Point, float],
        old: Sequence[Segment] = (),
        outward: Optional[Dict[Point, Point]] = None,
    ) -> Optional[List[Point]]:
        """The best path from one of *sources* to one of *targets* ({point: extra cost}).

        *old* is where the net ran before: such a path is preferred. *outward* gives the
        direction in which a pin wants its wire. None when there is no clean way.
        """
        for margin in (12, 45):
            path = self._search(net, sources, targets, old, outward or {}, margin * GRID)
            if path is not None:
                return path
        return None

    def _search(
        self,
        net: Net,
        sources: Dict[Point, float],
        targets: Dict[Point, float],
        old: Sequence[Segment],
        outward: Dict[Point, Point],
        margin: int,
    ) -> Optional[List[Point]]:
        every = list(sources) + list(targets)
        x0 = max(0, min(p[0] for p in every) - margin)
        x1 = max(p[0] for p in every) + margin
        y0 = max(0, min(p[1] for p in every) - margin)
        y1 = max(p[1] for p in every) + margin
        xs = sorted(set(range(-(-x0 // GRID) * GRID, x1 + 1, GRID)) | {p[0] for p in every})
        ys = sorted(set(range(-(-y0 // GRID) * GRID, y1 + 1, GRID)) | {p[1] for p in every})
        column = {x: i for i, x in enumerate(xs)}
        row = {y: i for i, y in enumerate(ys)}
        window = (xs[0], ys[0], xs[-1], ys[-1])
        near = _Near(self, net, window, old)
        goals = {(column[p[0]], row[p[1]]): cost for p, cost in targets.items()}
        spots = list(goals)

        def guess(i: int, j: int) -> float:
            return min(abs(xs[i] - xs[g]) + abs(ys[j] - ys[h]) for g, h in spots) / GRID * OLD_WAY

        best: Dict[Tuple[int, int, int], float] = {}
        came: Dict[Tuple[int, int, int], Tuple[int, int, int]] = {}
        heap: List[Tuple[float, float, Tuple[int, int, int]]] = []
        for p, extra in sources.items():
            if self.points.get(p, set()) - {net}:
                continue
            state = (column[p[0]], row[p[1]], -1)
            best[state] = extra
            heapq.heappush(heap, (extra + guess(state[0], state[1]), extra, state))
        while heap:
            _f, spent, state = heapq.heappop(heap)
            if spent > best.get(state, spent):
                continue
            i, j, facing = state
            if facing == 9:  # arrived
                path = []
                at: Optional[Tuple[int, int, int]] = came[state]
                while at is not None:
                    path.append((xs[at[0]], ys[at[1]]))
                    at = came.get(at)
                return simplify(path[::-1])
            here = (xs[i], ys[j])
            crossing = facing >= 0 and near.on_foreign_wire(here)
            if (i, j) in goals and facing >= 0 and not crossing:
                step = DIRECTIONS[facing]
                extra = goals[(i, j)]
                if here in outward and (-step[0], -step[1]) != outward[here]:
                    extra += SIDEWAYS
                self._push(heap, best, came, (i, j, 9), state, spent + extra, 0.0)
                # A path may also run on through its goal; the search goes on.
            for turn, (dx, dy) in enumerate(DIRECTIONS):
                if facing >= 0 and (turn + 2) % 4 == facing:
                    continue
                if crossing and turn != facing:
                    continue
                ni, nj = i + dx, j + dy
                if not (0 <= ni < len(xs) and 0 <= nj < len(ys)):
                    continue
                there = (xs[ni], ys[nj])
                price = near.step(here, there, turn % 2 == 0)
                if price is None:
                    continue
                if facing < 0:
                    if near.on_foreign_wire(here):
                        continue
                    if here in outward and (dx, dy) != outward[here]:
                        price += SIDEWAYS
                elif turn != facing:
                    price += BEND
                self._push(heap, best, came, (ni, nj, turn), state, spent + price, guess(ni, nj))
        return None

    @staticmethod
    def _push(heap, best, came, state, before, spent: float, ahead: float) -> None:  # type: ignore[no-untyped-def]
        if spent < best.get(state, float("inf")) - 1e-9:
            best[state] = spent
            came[state] = before
            heapq.heappush(heap, (spent + ahead, spent, state))


class _Near:
    """The obstacles of one search window, looked up per step."""

    def __init__(self, space: Space, net: Net, window: Box, old: Sequence[Segment]) -> None:
        self.space = space
        self.net = net
        self.rows: Dict[int, List[Tuple[int, int]]] = {}
        self.columns: Dict[int, List[Tuple[int, int]]] = {}
        self.slanted: List[Segment] = []
        self.own: List[Segment] = []
        for a, b, other in space.segments:
            if not _meets(a, b, window):
                continue
            if other == net:
                self.own.append((a, b))
                continue
            if a[1] == b[1]:
                self.rows.setdefault(a[1], []).append((min(a[0], b[0]), max(a[0], b[0])))
            elif a[0] == b[0]:
                self.columns.setdefault(a[0], []).append((min(a[1], b[1]), max(a[1], b[1])))
            else:
                self.slanted.append((a, b))
        self.bodies = [box for box, _ in space.bodies if _boxes_meet(box, window)]
        self.texts = [box for box in space.texts if _boxes_meet(box, window)]
        self.pins = [s for s in space.pins if _meets(*s, window)]
        self.old = [s for s in old if s[0][0] == s[1][0] or s[0][1] == s[1][1]]
        self._known: Dict[Tuple[Point, Point], Optional[float]] = {}
        self._on: Dict[Point, bool] = {}

    def on_foreign_wire(self, p: Point) -> bool:
        if p not in self._on:
            self._on[p] = (
                any(a <= p[0] <= b for a, b in self.rows.get(p[1], ()))
                or any(a <= p[1] <= b for a, b in self.columns.get(p[0], ()))
                or any(on_segment(p, a, b) for a, b in self.slanted)
            )
        return self._on[p]

    def step(self, a: Point, b: Point, flat: bool) -> Optional[float]:
        key = (a, b) if a < b else (b, a)
        if key not in self._known:
            self._known[key] = self._price(key[0], key[1], flat)
        return self._known[key]

    def _price(self, a: Point, b: Point, flat: bool) -> Optional[float]:
        for p in self.space.points_on(a, b):
            if self.space.points[p] - {self.net}:
                return None
        along = self.rows.get(a[1], ()) if flat else self.columns.get(a[0], ())
        low, high = (a[0], b[0]) if flat else (a[1], b[1])
        if any(s < high and e > low for s, e in along):
            return None
        if any(_overlap(a, b, c, d) for c, d in self.own):
            return None  # never draw a net twice in one place
        length = (high - low) / GRID
        ran_here = any(on_segment(a, c, d) and on_segment(b, c, d) for c, d in self.old)
        price = length * (OLD_WAY if ran_here else 1.0)
        for box in self.bodies:
            if _inside(a, b, box):
                price += IN_BODY * length
        for box in self.texts:
            if _inside(a, b, box):
                price += ON_TEXT * length
        for c, d in self.pins:
            if _cross(a, b, c, d) or _overlap(a, b, c, d):
                price += OVER_PIN
        across = self.columns if flat else self.rows
        for at in range(low // GRID, high // GRID + 1):
            # Count a crossing once: on the step that ends on the wire.
            line = at * GRID
            if low < line <= high:
                level = a[1] if flat else a[0]
                price += CROSSING * sum(s < level < e for s, e in across.get(line, ()))
        return price


def _inside(a: Point, b: Point, box: Box) -> int:
    """How much of the segment runs strictly inside the box (orthogonal segments)."""
    x0, y0, x1, y1 = box
    if a[1] == b[1]:
        if not y0 < a[1] < y1:
            return 0
        return max(0, min(max(a[0], b[0]), x1) - max(min(a[0], b[0]), x0))
    if a[0] == b[0]:
        if not x0 < a[0] < x1:
            return 0
        return max(0, min(max(a[1], b[1]), y1) - max(min(a[1], b[1]), y0))
    return 0


def _overlap(a: Point, b: Point, c: Point, d: Point) -> bool:
    """The segments run along each other for more than a point."""
    if (b[0] - a[0]) * (d[1] - c[1]) != (b[1] - a[1]) * (d[0] - c[0]):
        return False
    if (b[0] - a[0]) * (c[1] - a[1]) != (b[1] - a[1]) * (c[0] - a[0]):
        return False
    axis = 0 if a[0] != b[0] else 1
    low, high = max(min(a[axis], b[axis]), min(c[axis], d[axis])), min(
        max(a[axis], b[axis]), max(c[axis], d[axis])
    )
    return low < high


def _cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    """The segments cross at a point inside both."""

    def side(p: Point, q: Point, r: Point) -> int:
        turn = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return (turn > 0) - (turn < 0)

    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def _meets(a: Point, b: Point, box: Box) -> bool:
    return _boxes_meet((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])), box)


def _boxes_meet(a: Box, b: Box) -> bool:
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]
