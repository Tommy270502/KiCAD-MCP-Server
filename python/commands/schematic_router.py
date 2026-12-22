"""Orthogonal wire router for one schematic sheet.

Pure geometry: it knows nodes, edges, bodies and nets, no files and no KiCad.
``schematic_autowire`` fills it from a sheet and turns its result into wires.

The grid is KiCad's 1.27 mm grid, plus the lines of pins that lie off it.
Coordinates are KiCad's internal units (10000 per mm), so they compare exactly.
A wire of a net is a set of grid edges. Two nets never share an edge or a node;
they may cross where both run straight on, at a cost.

A search state is (node, direction of travel). Costs count in grid steps.
"""

import heapq
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

IU = 10000
STEP = 12700
Rect = Tuple[int, int, int, int]
Edge = Tuple[int, int]  # (node, 0) to the right of the node, (node, 1) below it

RIGHT, UP, LEFT, DOWN = 0, 1, 2, 3
INF = float("inf")

BEND = 4.0
CROSSING = 9.0
TEE = 1.0
CORNER_TEE = 3.0
SIDEWAYS = 4.0  # leaving a pin at a right angle to it draws a bend at the pin's tip
NEAR_BODY = 1.0
NEAR_WIRE = 0.5
NEAR_PIN = 1.5
OVER_TEXT = 8.0
OFF_GRID = 0.3
FOREIGN = -1


def opposite(direction: int) -> int:
    return (direction + 2) % 4


class Route(NamedTuple):
    edges: List[Edge]
    start: int
    end: int
    cost: float
    bends: int
    crossings: int
    length: float


class Grid:
    """The sheet as nodes and edges, with who occupies them."""

    def __init__(self, area: Rect, extra_x: Iterable[int] = (), extra_y: Iterable[int] = ()):
        def lines(low: int, high: int, extra: Iterable[int]) -> List[int]:
            first = -(-low // STEP)
            regular = {i * STEP for i in range(first, high // STEP + 1)}
            return sorted(regular | {v for v in extra if low <= v <= high})

        self.xs = lines(area[0], area[2], extra_x)
        self.ys = lines(area[1], area[3], extra_y)
        self.ix = {x: i for i, x in enumerate(self.xs)}
        self.iy = {y: i for i, y in enumerate(self.ys)}
        self.width, self.height = len(self.xs), len(self.ys)
        n = self.width * self.height
        # [0]: the edge to the right of a node, [1]: the edge below it
        self.wall = [bytearray(n), bytearray(n)]
        self.soft = [[0.0] * n, [0.0] * n]
        self.wire = [[0] * n, [0] * n]  # the net whose wire is on the edge
        self.across = [[0] * n, [0] * n]  # off-grid foreign wires crossed on the edge
        self.owner = [0] * n  # the only net that may use the node; 0: any
        self.pins: Dict[int, List[Tuple[int, int]]] = {}  # node: [(net, outward direction)]
        for i in range(self.width):
            for j in range(self.height):
                node = j * self.width + i
                if i == self.width - 1:
                    self.wall[0][node] = 1
                if j == self.height - 1:
                    self.wall[1][node] = 1
                if self.ys[j] % STEP:
                    self.soft[0][node] += OFF_GRID
                if self.xs[i] % STEP:
                    self.soft[1][node] += OFF_GRID
        self.dx = [(b - a) / STEP for a, b in zip(self.xs, self.xs[1:])] + [1.0]
        self.dy = [(b - a) / STEP for a, b in zip(self.ys, self.ys[1:])] + [1.0]

    # -- places ------------------------------------------------------------

    def node(self, x: int, y: int) -> Optional[int]:
        i, j = self.ix.get(x), self.iy.get(y)
        return None if i is None or j is None else j * self.width + i

    def point(self, node: int) -> Tuple[int, int]:
        return self.xs[node % self.width], self.ys[node // self.width]

    def neighbour(self, node: int, direction: int) -> Optional[int]:
        i, j = node % self.width, node // self.width
        if direction == RIGHT:
            return node + 1 if i + 1 < self.width else None
        if direction == LEFT:
            return node - 1 if i else None
        if direction == DOWN:
            return node + self.width if j + 1 < self.height else None
        return node - self.width if j else None

    def edge(self, node: int, direction: int) -> Edge:
        """The edge that leaves *node* in *direction* (which must exist)."""
        if direction == RIGHT:
            return node, 0
        if direction == LEFT:
            return node - 1, 0
        if direction == DOWN:
            return node, 1
        return node - self.width, 1

    def ends(self, edge: Edge) -> Tuple[int, int]:
        node, axis = edge
        return node, node + (self.width if axis else 1)

    def own_directions(self, node: int, net: int) -> List[int]:
        """The directions in which *net* has a wire at *node*."""
        found = []
        for direction in range(4):
            if self.neighbour(node, direction) is not None:
                base, axis = self.edge(node, direction)
                if self.wire[axis][base] == net:
                    found.append(direction)
        return found

    def edges_in(self, rect: Rect, axis: int) -> Iterable[int]:
        """Edges of one axis that touch the closed rectangle."""
        x0, y0, x1, y1 = rect
        xs, ys, width = self.xs, self.ys, self.width
        if axis == 0:
            columns = [i for i in range(width - 1) if xs[i] <= x1 and xs[i + 1] >= x0]
            rows = [j for j in range(self.height) if y0 <= ys[j] <= y1]
        else:
            columns = [i for i in range(width) if x0 <= xs[i] <= x1]
            rows = [j for j in range(self.height - 1) if ys[j] <= y1 and ys[j + 1] >= y0]
        for j in rows:
            for i in columns:
                yield j * width + i

    # -- filling -----------------------------------------------------------

    def block(self, rect: Rect) -> None:
        for axis in (0, 1):
            for e in self.edges_in(rect, axis):
                self.wall[axis][e] = 1

    def add_soft(self, rect: Rect, cost: float) -> None:
        for axis in (0, 1):
            soft = self.soft[axis]
            for e in self.edges_in(rect, axis):
                soft[e] += cost

    def add_wall(self, rect: Rect, by: int) -> None:
        """A wall that can be taken away again (by=-1)."""
        for axis in (0, 1):
            wall = self.wall[axis]
            for e in self.edges_in(rect, axis):
                wall[e] += by

    def keep_off(self, x: int, y: int) -> None:
        """No wire may touch this point: a foreign pin, wire end, junction or label."""
        node = self.node(x, y)
        if node is not None:
            self.owner[node] = FOREIGN
            return
        near = 3000
        self.block((x - near, y - near, x + near, y + near))

    def open_exit(self, node: int, direction: int, rect: Rect) -> None:
        """Let a pin's wire out of the outline around its symbol."""
        x0, y0, x1, y1 = rect
        while True:
            onward = self.neighbour(node, direction)
            if onward is None:
                return
            base, axis = self.edge(node, direction)
            self.wall[axis][base] = 0
            node = onward
            x, y = self.point(node)
            if not (x0 < x < x1 and y0 < y < y1):
                return

    def add_foreign_wire(self, a: Tuple[int, int], b: Tuple[int, int], net: int = FOREIGN) -> None:
        """An existing wire. Its ends are nodes of *net*; its middle may be crossed."""
        (ax, ay), (bx, by) = min(a, b), max(a, b)
        for x, y in ((ax, ay), (bx, by)):
            node = self.node(x, y)
            if net == FOREIGN:
                self.keep_off(x, y)
            elif node is not None:
                self.owner[node] = net
        if ay == by or ax == bx:
            axis = 0 if ay == by else 1
            line = self.iy.get(ay) if axis == 0 else self.ix.get(ax)
            if line is not None:
                rect = (ax, min(ay, by), bx, max(ay, by))
                for e in self.edges_in(rect, axis):
                    p, q = (self.point(n) for n in self.ends((e, axis)))
                    # touching at one point only is no overlap
                    if (
                        (min(q[0], bx) - max(p[0], ax) > 0)
                        if axis == 0
                        else (min(q[1], max(ay, by)) - max(p[1], min(ay, by)) > 0)
                    ):
                        self.wire[axis][e] = net
                return
            for e in self.edges_in((ax, min(ay, by), bx, max(ay, by)), 1 - axis):
                self.across[1 - axis][e] += 1
            return
        # diagonal: every edge it meets is crossed
        for axis in (0, 1):
            for e in self.edges_in((ax, min(ay, by), bx, max(ay, by)), axis):
                (px, py), (qx, qy) = (self.point(n) for n in self.ends((e, axis)))

                def side(x: int, y: int) -> int:
                    v = (bx - ax) * (y - ay) - (by - ay) * (x - ax)
                    return (v > 0) - (v < 0)

                if side(px, py) * side(qx, qy) <= 0:
                    self.wall[axis][e] = 1

    def lay(self, edges: Iterable[Edge], net: int) -> None:
        for node, axis in edges:
            self.wire[axis][node] = net

    # -- joining -----------------------------------------------------------

    def join_cost(self, node: int, direction: int, net: int) -> float:
        """What it costs to start (or end) a wire of *net* at *node*, leaving that way."""
        own = self.own_directions(node, net)
        if direction in own:
            return INF
        lines = set(own)
        cost = 0.0
        for _net, outward in self.pins.get(node, ()):
            if direction == opposite(outward):
                return INF
            lines.add(opposite(outward))
        if len(lines) >= 3:
            return INF  # a fourth line would make a four-way dot
        if not lines:
            return 0.0
        if len(lines) == 1:
            straight = opposite(direction) in lines
            if not straight:
                cost += SIDEWAYS if node in self.pins else BEND
        elif opposite(direction) in lines or len({d % 2 for d in lines}) == 1:
            cost += TEE + (CORNER_TEE if len({d % 2 for d in lines}) == 2 else 0.0)
        else:
            cost += TEE + CORNER_TEE
        return cost

    # -- searching ---------------------------------------------------------

    def step(self, node: int, direction: int, net: int, length_weight: float) -> float:
        """Cost of the edge itself, INF when it cannot be used."""
        base, axis = self.edge(node, direction)
        if self.wall[axis][base] or self.wire[axis][base]:
            return INF
        i, j = base % self.width, base // self.width
        length = self.dy[j] if axis else self.dx[i]
        cost = length * length_weight + self.soft[axis][base]
        if self.across[axis][base]:
            cost += CROSSING * self.across[axis][base]
        side = 1 if axis else self.width
        wires = self.wire[axis]
        for other in (base - side, base + side):
            if 0 <= other < len(wires) and wires[other] and wires[other] != net:
                cost += NEAR_WIRE * length
        return cost

    def crossed(self, node: int, direction: int, net: int) -> Optional[int]:
        """Foreign wires crossed when going straight over *node*; None: not possible."""
        owner = self.owner[node]
        if owner and owner != net:
            return None
        axis = 1 - direction % 2  # the wires that lie across
        ahead, behind = (UP, DOWN) if axis == 1 else (LEFT, RIGHT)
        count = 0
        for d in (ahead, behind):
            if self.neighbour(node, d) is not None:
                base, a = self.edge(node, d)
                if self.wire[a][base]:
                    count += 1
        if count == 1:
            return None  # a foreign wire ends here
        return count // 2

    def search(
        self,
        net: int,
        sources: Dict[int, float],
        targets: Dict[int, float],
        target_at: Optional[Callable[[int, int], float]] = None,
        length_weight: float = 1.0,
        limit: float = 400.0,
    ) -> Optional[Route]:
        """Cheapest way from one of *sources* to one of *targets*.

        Both map a node to an extra cost. ``target_at(node, direction of travel)``
        may accept further nodes (a free place for a power symbol, say).
        """
        width = self.width
        xs, ys = self.xs, self.ys
        spots = [self.point(n) for n in targets]
        few = spots if len(spots) <= 12 else None
        if spots and not few:
            box = (
                min(p[0] for p in spots),
                min(p[1] for p in spots),
                max(p[0] for p in spots),
                max(p[1] for p in spots),
            )
        guess: Dict[int, float] = {}

        def estimate(node: int) -> float:
            if target_at is not None:
                return 0.0
            known = guess.get(node)
            if known is None:
                x, y = xs[node % width], ys[node // width]
                if few:
                    known = min(
                        abs(x - a) + abs(y - b) + (STEP * BEND if x != a and y != b else 0)
                        for a, b in few
                    )
                else:
                    known = max(box[0] - x, 0, x - box[2]) + max(box[1] - y, 0, y - box[3])
                known = known / STEP * length_weight
                guess[node] = known
            return known

        best: Dict[int, float] = {}
        came: Dict[int, int] = {}
        heap: List[Tuple[float, int, float, int]] = []
        tick = 0

        def push(node: int, direction: int, cost: float, parent: int) -> None:
            nonlocal tick
            state = node * 4 + direction
            if cost < best.get(state, INF) and cost <= limit:
                best[state] = cost
                came[state] = parent
                tick += 1
                heapq.heappush(heap, (cost + estimate(node), tick, cost, state))

        # A state is "travelled into node"; the first edge is added here.
        for node, extra in sources.items():
            for direction in range(4):
                onward = self.neighbour(node, direction)
                if onward is None:
                    continue
                cost = extra + self.join_cost(node, direction, net)
                if cost < INF:
                    cost += self.step(node, direction, net, length_weight)
                if cost < INF:
                    push(onward, direction, cost, -node - 1)

        done: Set[int] = set()
        while heap:
            _f, _t, cost, state = heapq.heappop(heap)
            if state < 0:  # a target, all costs in
                return self._trace(-state - 1, came, cost)
            if state in done:
                continue
            done.add(state)
            node, direction = divmod(state, 4)
            owner = self.owner[node]
            if owner and owner != net:
                continue
            final = INF
            if node in targets:
                final = targets[node] + self.join_cost(node, opposite(direction), net)
            elif target_at is not None:
                final = target_at(node, direction)
            if final < INF:
                tick += 1
                heapq.heappush(heap, (cost + final, tick, cost + final, -state - 1))
            own = self.own_directions(node, net)
            if own or node in self.pins:
                continue  # touching the own net means joining it, not passing over it
            crossing = self.crossed(node, direction, net)
            if crossing is None:
                continue
            for turn in (0, 1, 3):
                if turn and crossing:
                    continue
                heading = (direction + turn) % 4
                onward = self.neighbour(node, heading)
                if onward is None:
                    continue
                edge_cost = self.step(node, heading, net, length_weight)
                if edge_cost == INF:
                    continue
                push(
                    onward,
                    heading,
                    cost + edge_cost + (BEND if turn else CROSSING * crossing),
                    state,
                )
        return None

    def _trace(self, state: int, came: Dict[int, int], cost: float) -> Route:
        edges: List[Edge] = []
        end = state // 4
        bends = crossings = 0
        length = 0.0
        previous = -1
        while state >= 0:
            node, direction = divmod(state, 4)
            if previous >= 0:
                if previous != direction:
                    bends += 1
                else:
                    crossings += self.crossed(node, direction, 0) or 0
            edge = self.edge(node, opposite(direction))
            edges.append(edge)
            crossings += self.across[edge[1]][edge[0]]
            i, j = edge[0] % self.width, edge[0] // self.width
            length += self.dy[j] if edge[1] else self.dx[i]
            previous = direction
            state = came[state]
        return Route(edges, -state - 1, end, cost, bends, crossings, length)

    def run_cost(
        self, a: int, b: int, net: int, length_weight: float = 1.0
    ) -> Tuple[float, List[Edge]]:
        """Cost and edges of the straight line between two nodes of one row or column."""
        if a == b:
            return 0.0, []
        a, b = min(a, b), max(a, b)
        axis = 0 if a // self.width == b // self.width else 1
        direction = DOWN if axis else RIGHT
        jump = self.width if axis else 1
        total = 0.0
        edges: List[Edge] = []
        node = a
        while node != b:
            if node != a:
                crossing = self.crossed(node, direction, net)
                if crossing is None:
                    return INF, []
                total += CROSSING * crossing
            cost = self.step(node, direction, net, length_weight)
            if cost == INF:
                return INF, []
            total += cost
            edges.append((node, axis))
            node += jump
        for end in (a, b):
            owner = self.owner[end]
            if owner and owner != net:
                return INF, []
            for d in (RIGHT, LEFT) if axis else (UP, DOWN):
                if self.neighbour(end, d) is not None:
                    base, ax = self.edge(end, d)
                    if self.wire[ax][base] not in (0, net):
                        return INF, []
        return total, edges

    # -- result ------------------------------------------------------------

    def segments(self, edges: Sequence[Edge], stops: Set[int], net: int) -> List[Tuple[int, int]]:
        """Edges joined into straight wires, split where a third line or a pin meets them."""
        pool = set(edges)
        wires = []
        for axis in (0, 1):
            jump = self.width if axis else 1
            for node, a in sorted(e for e in pool if e[1] == axis):
                if (node, a) not in pool:
                    continue
                pool.discard((node, a))
                start, end = node, node + jump
                while (
                    (end, axis) in pool
                    and end not in stops
                    and end not in self.pins
                    and len(self.own_directions(end, net)) == 2
                ):
                    pool.discard((end, axis))
                    end += jump
                wires.append((start, end))
        return wires
