"""Plan the wires, power symbols and labels of several nets on one sheet.

House style: a signal runs from pin to pin with few bends and carries one label.
A supply is a horizontal rail with one symbol, each pin drops from it. A ground
pin drops to a ground symbol, neighbours share one, and the symbols stand level.
All nets are planned together, then each is taken up and laid again while that
makes the sheet cheaper (length, bends, crossings, nearness to bodies and texts).
"""

import time
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

from commands.schematic_legibility import Sheet, text_box
from commands.schematic_router import (
    BEND,
    CROSSING,
    DOWN,
    FOREIGN,
    INF,
    IU,
    LEFT,
    NEAR_BODY,
    NEAR_PIN,
    OVER_TEXT,
    RIGHT,
    SIDEWAYS,
    STEP,
    UP,
    Edge,
    Grid,
    Rect,
    opposite,
)
from commands.schematic_wiring_model import Drawing, Pin, Point, inside

FRAME = 10 * IU
TITLE = (120 * IU, 44 * IU)
HAIR = 1000
# A power line may be long; its length counts less than a signal's.
POWER_LENGTH = 0.35
NEW_GROUND, OFF_LEVEL, NEW_SUPPLY = 1.5, 12.0, 45.0
MAX_CROSSINGS, MAX_BENDS, MAX_LENGTH = 3, 4, 100.0
VECTOR = {RIGHT: (1, 0), UP: (0, -1), LEFT: (-1, 0), DOWN: (0, 1)}
LABEL_ANGLE = {RIGHT: 0, UP: 90, LEFT: 180, DOWN: 270}


class Shape(NamedTuple):
    """How a power symbol is drawn, relative to its pin."""

    lib_id: str
    value: str
    down: bool
    body: Rect
    text: Rect


class Cluster:
    """Pins (and wires) that are joined already."""

    def __init__(self, pins: List[Pin], wires: List[int], on_net: bool = False):
        self.pins = pins
        self.wires = wires
        self.on_net = on_net  # it carries the net's name already
        self.spare = False  # a power symbol nobody wired yet
        self.nodes: Set[int] = set()


class State:
    """What the plan draws for one net."""

    def __init__(self) -> None:
        self.edges: Set[Edge] = set()
        self.symbols: List[int] = []
        self.labels: List[Tuple[int, int]] = []  # (node, direction the text runs)
        self.extra = 0.0
        self.levels_missed = 0
        self.crossings = 0
        self.apart = False  # labels stand in for a wire


class Job:
    """One net to wire."""

    def __init__(self, name: str, style: str, kind: str, shape: Optional[Shape]):
        self.id = 0
        self.name = name
        self.style = style
        self.kind = kind  # signal, supply, ground
        self.shape = shape
        self.clusters: List[Cluster] = []
        self.needs_name = False  # a label or symbol must still be drawn
        self.state = State()
        self.problem = ""
        self.notes: List[str] = []
        self.name_label: Optional[Tuple[int, int]] = None

    @property
    def weight(self) -> float:
        return 1.0 if self.kind == "signal" else POWER_LENGTH


def rect_of(box: Iterable[float], grow: int = 0) -> Rect:
    x0, y0, x1, y1 = (round(v * IU) for v in box)
    return x0 - grow, y0 - grow, x1 + grow, y1 + grow


def meets(a: Rect, b: Rect) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def label_rect(name: str, p: Point, direction: int) -> Rect:
    just = {"right" if direction in (LEFT, DOWN) else "left", "bottom"}
    angle = LABEL_ANGLE[direction]
    return rect_of(text_box(p[0] / IU, p[1] / IU, angle, name, (1.27, 1.27), just, is_label=True))


class Planner:
    def __init__(self, drawing: Drawing, sheet: Sheet, jobs: List[Job], budget: float = 2.5):
        self.drawing = drawing
        self.jobs = jobs
        self.deadline = time.monotonic() + budget
        self.levels: Set[int] = set()
        self.solid: List[Rect] = []  # nothing may be drawn over these
        self.placed: Dict[int, List[Rect]] = {}  # symbols and stub labels of this plan
        self._fits: Dict[Tuple[int, str], bool] = {}
        width, height = (round(v * IU) for v in sheet.page)
        self.area = (FRAME, FRAME, width - FRAME, height - FRAME)
        own_x, own_y = [], []
        for number, job in enumerate(jobs, 1):
            job.id = number
            for cluster in job.clusters:
                spots = [p.at for p in cluster.pins]
                for w in cluster.wires:
                    spots += [drawing.wires[w].a, drawing.wires[w].b]
                own_x += [x for x, _ in spots]
                own_y += [y for _, y in spots]
        self.grid = Grid(self.area, own_x, own_y)
        self._fill(sheet)

    # -- the sheet as it is --------------------------------------------------

    def _fill(self, sheet: Sheet) -> None:
        grid, drawing = self.grid, self.drawing
        net_at: Dict[Point, int] = {}
        net_of_wire: Dict[int, int] = {}
        for job in self.jobs:
            for cluster in job.clusters:
                net_at.update({p.at: job.id for p in cluster.pins})
                net_of_wire.update({w: job.id for w in cluster.wires})
        width, height = self.area[2] + FRAME, self.area[3] + FRAME
        title = (width - TITLE[0], height - TITLE[1], width - FRAME, height - FRAME)
        blocks = [title] + [rect_of(s.box) for s in drawing.sheets]
        for rect in blocks:
            grid.block((rect[0] + HAIR, rect[1] + HAIR, rect[2], rect[3]))
            self.solid.append(rect)
        for symbol in drawing.symbols:
            if symbol.box is None:
                continue
            outer = rect_of(symbol.box)
            grid.add_soft(tuple_grow(outer, STEP - HAIR), NEAR_BODY)
            grid.block(tuple_grow(outer, -HAIR))
            if symbol.core is not None:
                core = outline(symbol.core, symbol.pins)
                grid.block(core)
                for pin in symbol.pins:
                    grid.block(pin_line(pin, core))
            self.solid.append(tuple_grow(outer, -HAIR))
        for text in [*sheet.texts, *sheet.more_fields, *sheet.text_boxes]:
            rect = rect_of(text.box, -2 * HAIR)
            if rect[0] < rect[2] and rect[1] < rect[3]:
                grid.add_soft(rect, OVER_TEXT)
                self.solid.append(rect)
        # Room in front of every pin: it may be wired later.
        for pin in drawing.all_pins():
            dx, dy = VECTOR[pin.outward]
            x, y = pin.at
            front = sorted_rect(x + dx * HAIR, y + dy * HAIR, x + dx * STEP, y + dy * STEP)
            self.solid.append(tuple_grow(front, HAIR))
            across = (abs(dy), abs(dx))
            grid.add_soft(
                sorted_rect(
                    x + dx * STEP - across[0] * STEP // 2,
                    y + dy * STEP - across[1] * STEP // 2,
                    x + dx * STEP + across[0] * STEP // 2,
                    y + dy * STEP + across[1] * STEP // 2,
                ),
                NEAR_PIN / 2,
            )
        for index, wire in enumerate(drawing.wires):
            grid.add_foreign_wire(wire.a, wire.b, net_of_wire.get(index, FOREIGN))
        for wire in drawing.other_wires:
            grid.add_foreign_wire(wire.a, wire.b)
        own_groups = {drawing.group_of_wire(w) for w in net_of_wire}
        for p in [*drawing.junctions, *(label.at for label in drawing.labels)]:
            if drawing.group_of(p) not in own_groups:
                grid.keep_off(*p)
        for pin in drawing.all_pins():
            net = net_at.get(pin.at)
            node = grid.node(*pin.at)
            if net is None or node is None:
                grid.keep_off(*pin.at)
                continue
            grid.owner[node] = net
            grid.pins.setdefault(node, []).append((net, pin.outward))
            owner = (
                drawing.symbols[pin.symbol].box
                if pin.symbol >= 0
                else drawing.sheets[-1 - pin.symbol].box
            )
            if owner is not None:
                grid.open_exit(node, pin.outward, rect_of(owner))
        for job in self.jobs:
            for cluster in job.clusters:
                for pin in cluster.pins:
                    node = grid.node(*pin.at)
                    if node is None:
                        job.problem = f"{drawing.title(pin)} lies outside the sheet's frame"
                    else:
                        cluster.nodes.add(node)
                for w in cluster.wires:
                    wire = drawing.wires[w]
                    for p in (wire.a, wire.b):
                        node = grid.node(*p)
                        if node is not None:
                            cluster.nodes.add(node)
                    if wire.a[0] == wire.b[0] or wire.a[1] == wire.b[1]:
                        (x0, y0), (x1, y1) = min(wire.a, wire.b), max(wire.a, wire.b)
                        for x in [v for v in grid.xs if x0 <= v <= x1]:
                            for y in [v for v in grid.ys if min(y0, y1) <= v <= max(y0, y1)]:
                                cluster.nodes.add(grid.iy[y] * grid.width + grid.ix[x])

    # -- laying and taking up --------------------------------------------------

    def _put(self, job: Job, state: State) -> None:
        self.grid.lay(state.edges, job.id)
        boxes = []
        for node in state.symbols:
            if job.shape is not None:
                body, text = (moved(r, self.grid.point(node)) for r in job.shape[3:5])
                self.grid.add_wall(tuple_grow(body, -HAIR), 1)
                self.grid.add_soft(text, OVER_TEXT)
                boxes += [body, text]
        for node, direction in state.labels:
            rect = label_rect(job.name, self.grid.point(node), direction)
            self.grid.add_soft(rect, OVER_TEXT)
            boxes.append(rect)
        for node in [*state.symbols, *(n for n, _ in state.labels)]:
            if not self.grid.owner[node]:
                self.grid.owner[node] = job.id
                self._claimed.setdefault(job.id, set()).add(node)
        self.placed[job.id] = boxes
        job.state = state

    _claimed: Dict[int, Set[int]] = {}

    def _take(self, job: Job) -> State:
        state = job.state
        self.grid.lay(state.edges, 0)
        for node in state.symbols:
            if job.shape is not None:
                body, text = (moved(r, self.grid.point(node)) for r in job.shape[3:5])
                self.grid.add_wall(tuple_grow(body, -HAIR), -1)
                self.grid.add_soft(text, -OVER_TEXT)
        for node, direction in state.labels:
            self.grid.add_soft(label_rect(job.name, self.grid.point(node), direction), -OVER_TEXT)
        for node in self._claimed.pop(job.id, set()):
            self.grid.owner[node] = 0
        self.placed.pop(job.id, None)
        job.state = State()
        return state

    def _measure(self, job: Job, state: State) -> float:
        """Cost of a state that is not laid, against everything that is."""
        grid = self.grid
        total = state.extra
        lines: Dict[int, List[int]] = {}
        for node, axis in state.edges:
            total += grid.step(node, DOWN if axis else RIGHT, job.id, job.weight)
            a, b = grid.ends((node, axis))
            lines.setdefault(a, []).append(axis)
            lines.setdefault(b, []).append(axis)
        state.crossings = 0
        for node, axes in lines.items():
            if len(axes) == 2 and axes[0] == axes[1]:
                if node not in grid.pins:
                    n = grid.crossed(node, DOWN if axes[0] else RIGHT, job.id)
                    if n is None:
                        return INF
                    state.crossings += n
            elif len(axes) == 2:
                total += BEND
            elif len(axes) == 3:
                total += 1.0
        return total + CROSSING * state.crossings

    # -- places for symbols ------------------------------------------------------

    def _free(self, rects: Iterable[Rect], job: Job, wires: bool = True) -> bool:
        grid = self.grid
        for rect in rects:
            small = tuple_grow(rect, -HAIR)
            if any(meets(small, other) for boxes in self.placed.values() for other in boxes):
                return False
            if wires:
                for axis in (0, 1):
                    if any(grid.wire[axis][e] for e in grid.edges_in(small, axis)):
                        return False
        return True

    def _fixed_free(self, rects: Iterable[Rect]) -> bool:
        a = self.area
        for rect in rects:
            small = tuple_grow(rect, -HAIR)
            if small[0] < a[0] or small[1] < a[1] or small[2] > a[2] or small[3] > a[3]:
                return False
            if any(meets(small, other) for other in self.solid):
                return False
        return True

    def _fits_symbol(self, node: int, job: Job) -> bool:
        shape = job.shape
        assert shape is not None
        key = (node, shape.lib_id)
        p = self.grid.point(node)
        rects = [moved(shape.body, p), moved(shape.text, p)]
        if key not in self._fits:
            self._fits[key] = not (p[0] % STEP or p[1] % STEP) and self._fixed_free(rects)
        return self._fits[key] and self._free(rects, job)

    def _symbol_spot(self, job: Job, base: float) -> Callable[[int, int], float]:
        shape = job.shape
        assert shape is not None
        grid = self.grid

        def cost(node: int, direction: int) -> float:
            if grid.owner[node] or node in grid.pins:
                return INF
            if direction == (UP if shape.down else DOWN):
                return INF
            if any(
                grid.wire[a][e]
                for a, e in (
                    (axis, base_node)
                    for d in range(4)
                    if grid.neighbour(node, d) is not None
                    for base_node, axis in [grid.edge(node, d)]
                )
            ):
                return INF
            extra = base + (SIDEWAYS if direction in (LEFT, RIGHT) else 0.0)
            if shape.down and self.levels and grid.point(node)[1] not in self.levels:
                extra += OFF_LEVEL
            return extra if self._fits_symbol(node, job) else INF

        return cost

    # -- growing a net -------------------------------------------------------------

    def _grow(
        self,
        job: Job,
        state: State,
        tree: Set[int],
        rest: List[Cluster],
        symbol_cost: Optional[float] = None,
        strict: bool = False,
    ) -> List[Cluster]:
        """Join *rest* to *tree*, nearest first; returns what could not be joined."""
        grid = self.grid
        rest = list(rest)
        while rest:
            targets = {node: 0.0 for cluster in rest for node in cluster.nodes}
            route = grid.search(
                job.id,
                {node: 0.0 for node in tree},
                targets,
                length_weight=job.weight,
                limit=250.0,
            )
            if route is not None and symbol_cost is not None and route.cost > symbol_cost:
                route = None
            if route is not None and strict:
                if (
                    route.crossings > MAX_CROSSINGS
                    or route.bends > MAX_BENDS
                    or route.length > MAX_LENGTH
                ):
                    route = None
            if route is None:
                return rest
            grid.lay(route.edges, job.id)
            state.edges.update(route.edges)
            for edge in route.edges:
                tree.update(grid.ends(edge))
            hit = next(c for c in rest if route.end in c.nodes)
            rest.remove(hit)
            tree |= hit.nodes
        return []

    def _undo(self, state: State) -> None:
        self.grid.lay(state.edges, 0)

    def _best(self, job: Job, plans: Iterable[Callable[[], State]]) -> State:
        """The cheapest of several ways to draw the net; each is laid and taken up."""
        best, price = State(), INF
        for plan in plans:
            state = plan()
            self._undo(state)
            cost = self._measure(job, state)
            if cost < price or price == INF:
                best, price = state, cost
        return best

    # -- signals -------------------------------------------------------------------

    def _signal(self, job: Job) -> State:
        if len(job.clusters) < 2 and job.style != "label":
            return State()
        if job.style == "label":
            state = State()
            state.apart = True
            for cluster in job.clusters:
                if not cluster.on_net or not cluster.wires:
                    self._stub(job, state, cluster)
            return state

        def start(first: int) -> Callable[[], State]:
            def plan() -> State:
                state = State()
                tree = set(job.clusters[first].nodes)
                others = [c for i, c in enumerate(job.clusters) if i != first]
                pieces = [tree]
                strict = job.style == "auto"
                rest = self._grow(job, state, tree, others, strict=strict)
                if rest and job.style != "auto":
                    state.extra = 1000.0 * len(rest)
                    self.stuck[job.id] = rest
                    return state
                # What has no clean way gets a label on both sides.
                while rest:
                    state.apart = True
                    state.extra += 60.0
                    tree = set(rest[0].nodes)
                    pieces.append(tree)
                    rest = self._grow(job, state, tree, rest[1:], strict=strict)
                if len(pieces) > 1:
                    for nodes in pieces:
                        self._piece_label(job, state, nodes)
                return state

            return plan

        starts = range(min(len(job.clusters), 4)) if len(job.clusters) > 2 else [0]
        return self._best(job, [start(i) for i in starts])

    stuck: Dict[int, List[Cluster]] = {}

    def _piece_label(self, job: Job, state: State, nodes: Set[int]) -> None:
        """A label for one separate piece of a net: on its wire, else on a stub."""
        edges = {
            (n, a)
            for n in nodes
            for a in (0, 1)
            if self.grid.wire[a][n] == job.id and self.grid.ends((n, a))[1] in nodes
        }
        spot = self._label_spot(job, edges, tidy=True)
        if spot is not None:
            state.labels.append(spot)
            return
        cluster = next((c for c in job.clusters if c.nodes <= nodes and c.pins), job.clusters[0])
        self._stub(job, state, cluster)

    def _stub(self, job: Job, state: State, cluster: Cluster) -> None:
        """A short wire out of a pin with the net's label at its end."""
        grid = self.grid
        choice = None
        for pin in cluster.pins:
            node = grid.node(*pin.at)
            if node is None or grid.join_cost(node, pin.outward, job.id) == INF:
                continue
            edges: List[Edge] = []
            here = node
            for length in range(1, 9):
                onward = grid.neighbour(here, pin.outward)
                if onward is None or grid.step(here, pin.outward, job.id, 1.0) == INF:
                    break
                if length > 1 and grid.crossed(here, pin.outward, job.id) is None:
                    break
                edges.append(grid.edge(here, pin.outward))
                here = onward
                if grid.owner[here] or any(
                    grid.wire[grid.edge(here, d)[1]][grid.edge(here, d)[0]]
                    for d in range(4)
                    if grid.neighbour(here, d) is not None
                ):
                    continue
                rect = label_rect(job.name, grid.point(here), pin.outward)
                clear = self._fixed_free([rect]) and self._free([rect], job)
                cost = length + (0 if length == 2 else 2) + (0 if clear else 50)
                if choice is None or cost < choice[0]:
                    choice = (cost, list(edges), here, pin.outward)
        if choice is None:
            state.extra += 1000.0
            job.notes.append("no room for a label stub")
            return
        grid.lay(choice[1], job.id)
        state.edges.update(choice[1])
        state.labels.append((choice[2], choice[3]))

    # -- supplies -------------------------------------------------------------------

    def _riser(self, job: Job, cluster: Cluster, row: int) -> Tuple[float, Optional[int]]:
        """(cost, column) of the cheapest straight way from a cluster to a rail."""
        grid = self.grid
        best: Tuple[float, Optional[int]] = (30.0, None)
        for pin in cluster.pins:
            node = grid.node(*pin.at)
            if node is None:
                continue
            column, line = node % grid.width, node // grid.width
            if pin.outward in (UP, DOWN):
                ahead = row <= line if pin.outward == UP else row >= line
                if ahead:
                    cost, _ = grid.run_cost(row * grid.width + column, node, job.id, job.weight)
                    if cost < best[0]:
                        best = (cost, column)
                continue
            sign = 1 if pin.outward == RIGHT else -1
            for out in range(0 if row == line else 1, 5):
                turn = node + sign * out
                if turn // grid.width != line:
                    break
                a, _ = grid.run_cost(node, turn, job.id, job.weight)
                b, _ = grid.run_cost(row * grid.width + turn % grid.width, turn, job.id, job.weight)
                cost = a + b + (BEND if row != line else 0.0) + (0.5 if out == 1 else 0.0)
                if cost < best[0]:
                    best = (cost, turn % grid.width)
        return best

    def _rail_rows(self, job: Job, clusters: List[Cluster]) -> List[Tuple[float, int, int, int]]:
        grid = self.grid
        lines = [grid.iy[p.at[1]] for c in clusters for p in c.pins if p.at[1] in grid.iy]
        spare = {grid.iy[p.at[1]] for c in clusters if c.spare for p in c.pins}
        found = []
        for row in range(max(0, min(lines) - 14), max(lines) + 1):
            if grid.ys[row] % STEP and row not in lines:
                continue
            total = 0.0
            columns = []
            for cluster in clusters:
                cost, column = self._riser(job, cluster, row)
                total += cost
                if column is not None:
                    columns.append(column)
            if len(columns) < 2:
                continue
            low, high = min(columns), max(columns)
            cost, _ = grid.run_cost(
                row * grid.width + low, row * grid.width + high, job.id, job.weight
            )
            if cost < INF:
                found.append((total + cost - (8.0 if row in spare else 0.0), row, low, high))
        return sorted(found)

    def _supply(self, job: Job) -> State:
        grid = self.grid
        known = [c for c in job.clusters if c.on_net and not c.spare]
        loose = [c for c in job.clusters if not c.on_net or c.spare]
        own_symbol = NEW_SUPPLY if job.shape is not None and job.style == "auto" else None

        def finish(state: State, tree: Set[int], rest: List[Cluster], named: bool) -> State:
            if not named and job.shape is not None:
                self._add_symbol(job, state, tree)
            for cluster in rest:
                if cluster.spare:
                    state.extra += 100.0
                    continue
                if job.shape is None or job.style == "wire":
                    self.stuck.setdefault(job.id, []).append(cluster)
                    state.extra += 1000.0
                    continue
                self._own_symbol(job, state, set(cluster.nodes))
            return state

        def grown(first: Cluster, others: List[Cluster]) -> Callable[[], State]:
            def plan() -> State:
                state = State()
                tree = set(first.nodes)
                rest = self._grow(job, state, tree, others, own_symbol)
                named = any(c.on_net for c in [first, *others] if c not in rest)
                return finish(state, tree, rest, named)

            return plan

        def railed(row: int, low: int, high: int, clusters: List[Cluster]) -> Callable[[], State]:
            def plan() -> State:
                state = State()
                line = row * grid.width
                _, edges = grid.run_cost(line + low, line + high, job.id)
                grid.lay(edges, job.id)
                state.edges.update(edges)
                tree = {n for e in edges for n in grid.ends(e)}
                on_rail = [c for c in clusters if c.nodes & tree]
                for c in on_rail:
                    tree |= c.nodes
                rest = [c for c in clusters if c not in on_rail]
                rest = self._grow(job, state, tree, rest, own_symbol)
                self._trim(job, state)
                tree = {n for e in state.edges for n in grid.ends(e)}
                named = any(c.on_net for c in clusters if c not in rest)
                return finish(state, tree, rest, named)

            return plan

        if known:
            # The net is drawn already: its new pins join the nearest piece of it.
            both = Cluster([], [], True)
            both.nodes = {n for c in known for n in c.nodes}
            return self._best(job, [grown(both, loose)])
        if not loose:
            return State()
        if len(loose) == 1:
            return self._best(job, [grown(loose[0], [])])
        plans = [
            railed(row, low, high, loose)
            for _cost, row, low, high in self._rail_rows(job, loose)[:3]
        ]
        plans.append(grown(loose[0], loose[1:]))
        return self._best(job, plans)

    def _trim(self, job: Job, state: State) -> None:
        """Take off rail ends that lead nowhere."""
        grid = self.grid
        busy = True
        while busy:
            busy = False
            count: Dict[int, List[Edge]] = {}
            for edge in state.edges:
                for n in grid.ends(edge):
                    count.setdefault(n, []).append(edge)
            for n, edges in count.items():
                if (
                    len(edges) == 1
                    and n not in grid.pins
                    and len(grid.own_directions(n, job.id)) == 1
                ):
                    state.edges.discard(edges[0])
                    grid.lay(edges, 0)
                    busy = True
                    break

    def _add_symbol(self, job: Job, state: State, tree: Set[int]) -> None:
        """One power symbol on the drawn net, standing on it where there is room."""
        grid = self.grid
        shape = job.shape
        assert shape is not None
        away = DOWN if shape.down else UP
        lowest = min((grid.point(n)[0] for n in tree), default=0)
        best = None
        for node in tree:
            join = grid.join_cost(node, away, job.id)
            if join == INF or not self._fits_symbol(node, job):
                continue
            x, y = grid.point(node)
            level = [n for n in grid.own_directions(node, job.id) if n in (LEFT, RIGHT)]
            cost = join + (0.0 if level else 4.0) + (3.0 if node in grid.pins else 0.0)
            cost += 0.05 * (x - lowest) / STEP + 0.02 * y / STEP
            if best is None or cost < best[0]:
                best = (cost, node)
        if best is not None:
            state.symbols.append(best[1])
            return
        self._own_symbol(job, state, tree)

    def _own_symbol(
        self, job: Job, state: State, tree: Set[int], targets: Optional[Dict[int, float]] = None
    ) -> bool:
        """A wire from *tree* to a power symbol of its own, or to one of *targets*."""
        grid = self.grid
        base = NEW_GROUND if job.kind == "ground" else NEW_SUPPLY
        if any(c.spare and not self._touched(c, state) for c in job.clusters):
            base += 15.0  # use the symbol that is there
        route = grid.search(
            job.id,
            {n: 0.0 for n in tree},
            targets or {},
            target_at=self._symbol_spot(job, base),
            length_weight=job.weight,
            limit=90.0,
        )
        if route is None:
            state.extra += 1000.0
            self.stuck.setdefault(job.id, []).append(Cluster([], []))
            return False
        grid.lay(route.edges, job.id)
        state.edges.update(route.edges)
        if not targets or route.end not in targets:
            shape = job.shape
            assert shape is not None
            state.symbols.append(route.end)
            self.placed.setdefault(job.id, []).extend(
                moved(r, grid.point(route.end)) for r in (shape.body, shape.text)
            )
            state.extra += base
            if shape.down and self.levels and grid.point(route.end)[1] not in self.levels:
                state.extra += OFF_LEVEL
        return True

    # -- grounds --------------------------------------------------------------------

    def _ground(self, job: Job) -> State:
        def plan() -> State:
            state = State()
            shared: Set[int] = set()
            for cluster in job.clusters:
                if cluster.on_net:
                    shared |= cluster.nodes
            waiting = [c for c in job.clusters if not c.on_net]
            waiting.sort(key=lambda c: (-max(p.at[1] for p in c.pins), c.pins[0].at[0]))
            for cluster in waiting:
                before = set(state.edges)
                targets = {n: 0.0 for n in shared} if job.style != "power" else {}
                if self._own_symbol(job, state, set(cluster.nodes), targets):
                    for edge in state.edges - before:
                        shared.update(self.grid.ends(edge))
                    shared |= cluster.nodes
            spare = [c for c in job.clusters if c.spare and not self._touched(c, state)]
            rest = shared - {n for c in spare for n in c.nodes}
            for cluster in spare if rest else []:
                self._grow(job, state, rest, [cluster], symbol_cost=60.0)
            return state

        def drawn() -> State:
            state = plan()
            self.placed.pop(job.id, None)
            return state

        return self._best(job, [drawn])

    def _touched(self, cluster: Cluster, state: State) -> bool:
        return any(n in cluster.nodes for e in state.edges for n in self.grid.ends(e))

    def _pick_levels(self) -> None:
        """The heights the ground symbols of neighbouring parts should share."""
        heights = sorted(
            (
                self.grid.point(n)[1]
                for job in self.jobs
                if job.kind == "ground"
                for n in [
                    *job.state.symbols,
                    *(n for c in job.clusters if c.spare for n in c.nodes),
                ]
            ),
            reverse=True,
        )
        self.levels = set()
        for y in heights:
            if not any(0 <= level - y <= 24 * STEP for level in self.levels):
                self.levels.add(y)

    # -- all nets -------------------------------------------------------------------

    def _plan(self, job: Job) -> State:
        self.stuck.pop(job.id, None)
        job.notes = []
        self.placed.pop(job.id, None)
        if job.style == "power" or job.kind == "ground" and job.style != "wire" and job.shape:
            if job.shape is not None and job.style == "power" and job.kind != "ground":
                return self._best(job, [lambda: self._each_symbol(job)])
            state = self._ground(job)
        elif job.kind != "signal" and job.style in ("auto", "wire"):
            state = self._supply(job)
            if state.extra >= 1000.0 and job.shape is None and job.style == "auto":
                self.placed.pop(job.id, None)
                self.stuck.pop(job.id, None)
                state = self._signal(job)
        else:
            state = self._signal(job)
        self.placed.pop(job.id, None)
        return state

    def _each_symbol(self, job: Job) -> State:
        state = State()
        for cluster in job.clusters:
            if not cluster.on_net:
                self._own_symbol(job, state, set(cluster.nodes))
        return state

    def run(self) -> None:
        self._claimed, self.stuck = {}, {}
        jobs = [j for j in self.jobs if not j.problem]

        def spread(job: Job) -> float:
            spots = [p.at for c in job.clusters for p in c.pins]
            w = max(x for x, _ in spots) - min(x for x, _ in spots)
            h = max(y for _, y in spots) - min(y for _, y in spots)
            return w + h + (20 * STEP if w and h else 0)

        order = {"supply": 0, "signal": 1, "ground": 2}
        jobs.sort(key=lambda j: (order[j.kind], spread(j)))
        for job in jobs:
            self._put(job, self._plan(job))
        self._pick_levels()
        for job in jobs:
            if job.kind == "ground":
                self._take(job)
                self._put(job, self._plan(job))
        for _round in range(4):
            changed = False
            for job in jobs:
                if time.monotonic() > self.deadline:
                    break
                old = self._take(job)
                before = self._measure(job, old)
                new = self._plan(job)
                if self._measure(job, new) < before - 0.01:
                    changed = True
                else:
                    new = old
                self._put(job, new)
            changed = self._swap(jobs) or changed
            if not changed or time.monotonic() > self.deadline:
                break
        self._check(jobs)
        for job in jobs:
            if job.shape is None:
                if job.needs_name and not job.state.labels and not job.problem:
                    self._name(job)

    def _swap(self, jobs: List[Job]) -> bool:
        """Nets that cross: lay both again in the other order."""
        changed = False
        crossing = [j for j in jobs if j.state.crossings and j.kind == "signal"]
        for i, a in enumerate(crossing):
            for b in crossing[i + 1 :]:
                if time.monotonic() > self.deadline:
                    return changed
                if not self._cross(a, b):
                    continue
                old_a, old_b = self._take(a), self._take(b)
                first = self._measure(a, old_a)
                self._put(a, old_a)
                before = first + self._measure(b, old_b)
                self._take(a)
                best = None
                for one, two in ((a, b), (b, a)):
                    new_one = self._plan(one)
                    cost = self._measure(one, new_one)
                    self._put(one, new_one)
                    new_two = self._plan(two)
                    cost += self._measure(two, new_two)
                    self._take(one)
                    if best is None or cost < best[0]:
                        best = (cost, one, new_one, two, new_two)
                if best is not None and best[0] < before - 0.01:
                    self._put(best[1], best[2])
                    self._put(best[3], best[4])
                    changed = True
                else:
                    self._put(a, old_a)
                    self._put(b, old_b)
        return changed

    def _cross(self, a: Job, b: Job) -> bool:
        def nodes(job: Job) -> Set[int]:
            return {n for e in job.state.edges for n in self.grid.ends(e)}

        return bool(nodes(a) & nodes(b))

    def _check(self, jobs: List[Job]) -> None:
        for job in jobs:
            stuck = self.stuck.get(job.id)
            if stuck and job.state.extra >= 1000.0:
                pins = [self.drawing.title(p) for c in stuck for p in c.pins]
                named = " ".join(pins) or "a pin"
                job.problem = (
                    f"no free way for a wire to {named}"
                    if job.shape is None or job.style == "wire"
                    else f"no room for a wire or a {job.shape.value} symbol"
                )
            elif job.state.extra >= 1000.0:
                job.problem = "no room for a wire or a label"
            if job.problem:
                self._take(job)

    # -- labels ----------------------------------------------------------------------

    def _label_spot(
        self, job: Job, edges: Set[Edge], tidy: bool = False
    ) -> Optional[Tuple[int, int]]:
        """(node, direction) for the net's label on one of its wires.

        On the longest horizontal piece where the text is free, a little in from its
        left end; else beside a vertical piece. tidy: None rather than a poor place.
        """
        grid = self.grid
        best = None
        length = label_rect(job.name, (0, 0), RIGHT)[2]
        for axis in (0, 1):
            jump = grid.width if axis else 1
            pool = {n for n, a in edges if a == axis}
            for first in sorted(pool):
                if first - jump in pool:
                    continue
                last = first
                run = [first]
                while last in pool:
                    last += jump
                    run.append(last)
                x0, y0 = grid.point(first)
                x1, y1 = grid.point(last)
                room = (x1 - x0) + (y1 - y0)
                for i, node in enumerate(run):
                    x, y = grid.point(node)
                    if node in grid.pins or self._foreign_at(node, job.id):
                        continue
                    if len(grid.own_directions(node, job.id)) > 2 or (x % STEP or y % STEP):
                        continue
                    left = (x1 - x) if axis == 0 else (y - y0)
                    rect = label_rect(job.name, (x, y), UP if axis else RIGHT)
                    clear = self._fixed_free([rect]) and self._free([rect], job)
                    in_from_end = i if axis == 0 else len(run) - 1 - i
                    cost = (0.0 if clear else 100.0) + (12.0 if axis else 0.0)
                    cost += 15.0 * max(0, length - left) / max(length, 1)
                    cost += abs(in_from_end - 2) * 0.3 - min(room / STEP, 30) * 0.2
                    if best is None or cost < best[0]:
                        best = (cost, node, UP if axis else RIGHT, clear)
        if best is None or tidy and (not best[3] or best[0] > 14.0):
            return None
        if not best[3]:
            job.notes.append("its label overlaps something")
        return best[1], best[2]

    def _foreign_at(self, node: int, net: int) -> bool:
        grid = self.grid
        return any(
            grid.wire[grid.edge(node, d)[1]][grid.edge(node, d)[0]] not in (0, net)
            for d in range(4)
            if grid.neighbour(node, d) is not None
        )

    def _name(self, job: Job) -> None:
        grid = self.grid
        nodes = {n for c in job.clusters for n in c.nodes}
        nodes |= {n for e in job.state.edges for n in grid.ends(e)}
        edges = {(n, a) for n in nodes for a in (0, 1) if grid.wire[a][n] == job.id}
        state = self._take(job)
        grid.lay(state.edges, job.id)
        spot = self._label_spot(job, edges)
        if spot is not None:
            state.labels.append(spot)
        else:
            self._stub(job, state, next(c for c in job.clusters if c.pins))
        grid.lay(state.edges, 0)
        self._put(job, state)
        if state.extra >= 1000.0:
            job.problem = f'no room for the label "{job.name}"'

    # -- result ----------------------------------------------------------------------

    def wires_of(self, job: Job) -> List[Tuple[Point, Point]]:
        stops = {*job.state.symbols}
        found = self.grid.segments(sorted(job.state.edges), stops, job.id)
        return [(self.grid.point(a), self.grid.point(b)) for a, b in found]

    def junctions_of(self, job: Job) -> List[Point]:
        """Dots the net needs: three lines on a point, or an end on another wire's middle."""
        drawing = self.drawing
        new = self.wires_of(job)
        old = [drawing.wires[w] for c in job.clusters for w in c.wires]
        lines: Dict[Point, int] = {}
        for a, b in [*new, *((w.a, w.b) for w in old)]:
            lines[a] = lines.get(a, 0) + 1
            lines[b] = lines.get(b, 0) + 1
        # Stacked pins of one part are drawn as one line.
        pins = [at for _part, at in {(p.symbol, p.at) for c in job.clusters for p in c.pins}]
        pins += [self.grid.point(n) for n in job.state.symbols]
        for p in pins:
            lines[p] = lines.get(p, 0) + 1
        touched = {p for wire in new for p in wire} | set(pins)
        return sorted(
            p
            for p in touched
            if p not in drawing.junctions and lines[p] + 2 * sum(inside(p, w) for w in old) >= 3
        )


def tuple_grow(rect: Rect, by: int) -> Rect:
    return rect[0] - by, rect[1] - by, rect[2] + by, rect[3] + by


def sorted_rect(x0: int, y0: int, x1: int, y1: int) -> Rect:
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def moved(rect: Rect, by: Point) -> Rect:
    return rect[0] + by[0], rect[1] + by[1], rect[2] + by[0], rect[3] + by[1]


def outline(core: Iterable[float], pins: Iterable[Pin]) -> Rect:
    """A body no wire may touch, except on a side that a pin's tip lies on."""
    x0, y0, x1, y1 = rect_of(core)
    tips = [p.at for p in pins]
    return (
        x0 + (HAIR if any(x == x0 for x, _ in tips) else -HAIR),
        y0 + (HAIR if any(y == y0 for _, y in tips) else -HAIR),
        x1 - (HAIR if any(x == x1 for x, _ in tips) else -HAIR),
        y1 - (HAIR if any(y == y1 for _, y in tips) else -HAIR),
    )


def pin_line(pin: Pin, core: Rect) -> Rect:
    """The pin's drawn line without its tip, from just behind the tip to the body."""
    x, y = pin.at
    dx, dy = VECTOR[opposite(pin.outward)]
    x0, y0 = x + dx * 2 * HAIR, y + dy * 2 * HAIR
    if dx:
        x1 = max(x0, core[0]) if dx > 0 else min(x0, core[2])
        return tuple_grow(sorted_rect(x0, y0, x1, y0), HAIR // 2)
    y1 = max(y0, core[1]) if dy > 0 else min(y0, core[3])
    return tuple_grow(sorted_rect(x0, y0, x0, y1), HAIR // 2)
