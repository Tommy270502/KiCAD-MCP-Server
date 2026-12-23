"""Where parts fit on a board: real courtyards, pads, keep-outs and the outline.

`LayoutBoard` reads a board once and answers "is this spot free?" and "which free spot
is best?" for a part in any rotation. ``place_parts`` and ``suggest_placement`` work on
it, so both follow the same rules:

- courtyards on the same side never overlap (KiCad's own courtyard polygons; a part
  without one counts with its pads and body plus 0.25 mm),
- the courtyard stays inside the outline, except of a part put over an edge on purpose,
  and pads keep the board's copper-to-edge clearance,
- nothing lands in a keep-out of the board or of another footprint (antenna areas), and
  through-hole pads keep the other side free below them.

Shapes are drawn into bitmaps of 0.05 mm cells (0.1 mm on large boards); a spot is free
when the summed-area table over the part's rectangles is zero. All lengths are mm, y
grows downwards, and angles turn as KiCad's do (90 degrees moves a pad from +x to -y).
"""

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pcbnew
from utils.board_items import clone_footprint

NM = 1e6
Point = Tuple[float, float]
Poly = List[Point]
Rect = Tuple[int, int, int, int]  # x0, y0, x1, y1 in cells, end exclusive

SIDES = ("F", "B")
OUTWARD = {"left": (-1, 0), "right": (1, 0), "top": (0, -1), "bottom": (0, 1)}
_CONNECTOR_REF = re.compile(r"^(J|P|CN|CON|USB|X)\d", re.I)
_CONNECTOR_LIB = re.compile(r"connector|jumper|terminalblock|pinheader|pinsocket", re.I)


def rotate(x: float, y: float, degrees: float) -> Point:
    """A point turned about the origin the way KiCad turns a footprint."""
    quarters: Dict[float, Point] = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    quarter = quarters.get(degrees % 360)
    if quarter:
        c, s = quarter
    else:
        c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return x * c + y * s, -x * s + y * c


def _box(points: Sequence[Point]) -> Tuple[float, float, float, float]:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _corners(b: Tuple[float, float, float, float]) -> Poly:
    return [(b[0], b[1]), (b[2], b[1]), (b[2], b[3]), (b[0], b[3])]


def _item_box(item: Any) -> Tuple[float, float, float, float]:
    b = item.GetBoundingBox()
    return b.GetLeft() / NM, b.GetTop() / NM, b.GetRight() / NM, b.GetBottom() / NM


def polys_of(shape: Any) -> List[Poly]:
    """The outlines of a SHAPE_POLY_SET in mm. Holes are ignored (they count as filled)."""
    out = []
    for i in range(shape.OutlineCount()):
        chain = shape.Outline(i)
        pts = [chain.CPoint(k) for k in range(chain.PointCount())]
        out.append([(p.x / NM, p.y / NM) for p in pts])
    return [p for p in out if len(p) > 2]


def _shape_box(item: Any) -> Tuple[float, float, float, float]:
    """Extent of a drawing without its line width."""
    x1, y1, x2, y2 = _item_box(item)
    try:
        half = item.GetWidth() / NM / 2
    except (AttributeError, TypeError):
        half = 0.0
    return x1 + half, y1 + half, x2 - half, y2 - half


def _layer_boxes(fp: Any, layers: Sequence[int]) -> List[Tuple[float, float, float, float]]:
    return [
        _shape_box(g)
        for g in fp.GraphicalItems()
        if g.GetLayer() in layers and g.GetClass() == "PCB_SHAPE"
    ]


class Pad:
    __slots__ = ("number", "name", "net", "box", "through", "type")

    def __init__(self, number, name, net, box, through, ptype):
        self.number, self.name, self.net = number, name, net
        self.box, self.through, self.type = box, through, ptype


class Part:
    """One footprint: its shapes about its own origin at 0 degrees, and where it is."""

    def __init__(self, fp: Any):
        self.fp = fp
        self.ref = str(fp.GetReference())
        self.value = str(fp.GetValue())
        self.lib = str(fp.GetFPID().GetUniStringLibId())
        self.locked = bool(fp.IsLocked())
        self.sheet = str(fp.GetSheetname() or "/")
        self.reload()

    def reload(self) -> None:
        """Read the shapes and the place again (after a flip)."""
        fp = self.fp
        pos = fp.GetPosition()
        self.x, self.y = pos.x / NM, pos.y / NM
        self.angle = float(fp.GetOrientationDegrees()) % 360
        self.side = "B" if fp.IsFlipped() else "F"
        flat = clone_footprint(fp)
        flat.SetPosition(pcbnew.VECTOR2I(0, 0))
        flat.SetOrientationDegrees(0)
        flat.BuildCourtyardCaches()
        self._read_shapes(flat)
        self._cache: Dict[Any, Any] = {}

    def _read_shapes(self, fp: Any) -> None:
        self.pads: List[Pad] = []
        for p in fp.Pads():
            through = bool(p.GetDrillSize().x)
            args = (str(p.GetNumber()), str(p.GetPinFunction()), str(p.GetNetname()))
            self.pads.append(Pad(*args, _item_box(p), through, str(p.GetPinType())))
        fab = _layer_boxes(fp, (pcbnew.F_Fab, pcbnew.B_Fab))
        solid = [p.box for p in self.pads] + fab
        self.courts: Dict[str, List[Poly]] = {}
        for side, layer in zip(SIDES, (pcbnew.F_CrtYd, pcbnew.B_CrtYd)):
            polys = polys_of(fp.GetCourtyard(layer))
            if polys:
                self.courts[side] = polys
        self.no_courtyard = not self.courts
        if not self.courts and self.pads:
            x1, y1, x2, y2 = _box([c for b in solid for c in _corners(b)])
            grown = (x1 - 0.25, y1 - 0.25, x2 + 0.25, y2 + 0.25)
            self.courts[self.side] = [_corners(grown)]
        #: Rule areas that come with the footprint and keep copper or parts out, per side
        self.keepouts: Dict[str, List[Poly]] = {"F": [], "B": []}
        for z in fp.Zones():
            if z.GetIsRuleArea() and _keeps_parts_out(z):
                for side, layer in zip(SIDES, (pcbnew.F_Cu, pcbnew.B_Cu)):
                    if z.IsOnLayer(layer):
                        self.keepouts[side] += polys_of(z.Outline())
        boxes = solid or [_box(p) for polys in self.courts.values() for p in polys]
        body = [c for b in (fab or boxes) for c in _corners(b)] or [(0.0, 0.0)]
        self.body = _box(body)
        pads = [c for p in self.pads for c in _corners(p.box)] or [(0.0, 0.0)]
        self.pad_box = _box(pads)
        self._find_front(fp)

    @property
    def is_connector(self) -> bool:
        return bool(_CONNECTOR_REF.match(self.ref) or _CONNECTOR_LIB.search(self.lib))

    def _find_front(self, fp: Any) -> None:
        """The side that belongs at the board edge, and how far it goes over it.

        ``front`` is a unit vector at 0 degrees, ``overhang`` how far the body reaches
        beyond the edge, ``front_from`` what told us; ``front`` is None for a part that
        looks the same from all sides (a vertical header).
        """
        self.front: Optional[Tuple[int, int]] = None
        self.overhang = 0.0
        self.front_from = ""
        areas = [p for polys in self.keepouts.values() for p in polys]
        if areas:
            kx1, ky1, kx2, ky2 = _box([pt for p in areas for pt in p])
            x1, y1, x2, y2 = self.pad_box
            # The antenna area lies wholly beyond the pads on one side.
            for way, near in {
                (0, -1): (ky2 <= y1 + 1.0, -ky2),
                (0, 1): (ky1 >= y2 - 1.0, ky1),
                (-1, 0): (kx2 <= x1 + 1.0, -kx2),
                (1, 0): (kx1 >= x2 - 1.0, kx1),
            }.items():
                if near[0]:
                    self.front, self.front_from = way, "antenna"
                    self.overhang = max(0.0, self.extent(way) - near[1])
                    return
        line = self._drawn_edge(fp)
        if line:
            self.front, at = line
            self.overhang, self.front_from = self.extent(self.front) - at, "PCB edge line"
            return
        if not self.is_connector:
            return
        beyond = {way: self.extent(way) - _reach(self.pad_box, way) for way in OUTWARD.values()}
        way = max(beyond, key=lambda w: beyond[w])
        if beyond[way] - beyond[(-way[0], -way[1])] >= 1.0:
            self.front, self.front_from = way, "body outline"

    def _drawn_edge(self, fp: Any) -> Optional[Tuple[Tuple[int, int], float]]:
        """The board edge some connector footprints draw, with the words "PCB Edge"."""
        texts = [
            g
            for g in fp.GraphicalItems()
            if g.GetClass() == "PCB_TEXT" and "PCB EDGE" in str(g.GetText()).upper()
        ]
        if not texts:
            return None
        lines = _layer_boxes(fp, (pcbnew.Dwgs_User, pcbnew.Cmts_User, texts[0].GetLayer()))
        at = texts[0].GetPosition()
        tx, ty = at.x / NM, at.y / NM
        best = None
        cx, cy = (self.pad_box[0] + self.pad_box[2]) / 2, (self.pad_box[1] + self.pad_box[3]) / 2
        for x1, y1, x2, y2 in lines:
            if y2 - y1 < 0.05 < x2 - x1:
                off, way, pos = abs(y1 - ty), (0, 1 if y1 > cy else -1), y1
            elif x2 - x1 < 0.05 < y2 - y1:
                off, way, pos = abs(x1 - tx), (1 if x1 > cx else -1, 0), x1
            else:
                continue
            if off < 3 and (best is None or off < best[0]):
                best = (off, way, pos * (way[0] or way[1]))
        return (best[1], best[2]) if best else None

    def extent(self, way: Tuple[int, int]) -> float:
        """How far the body reaches from the origin towards *way*, at 0 degrees."""
        return _reach(self.body, way)

    def pads_at(self, angle: float) -> List[Tuple[Pad, float, float, float, float]]:
        """(pad, centre x, centre y, half width, half height) about the origin."""
        key = ("pads", angle)
        if key not in self._cache:
            out = []
            for p in self.pads:
                x1, y1, x2, y2 = _box([rotate(*c, angle) for c in _corners(p.box)])
                out.append((p, (x1 + x2) / 2, (y1 + y2) / 2, (x2 - x1) / 2, (y2 - y1) / 2))
            self._cache[key] = out
        return self._cache[key]

    def court_box(self, angle: Optional[float] = None) -> Tuple[float, float, float, float]:
        """Box around the courtyards about the origin."""
        a = self.angle if angle is None else angle
        pts = [rotate(*p, a) for polys in self.courts.values() for poly in polys for p in poly]
        return _box(pts or [rotate(*c, a) for c in _corners(self.body)])

    def body_box(self, angle: float) -> Tuple[float, float, float, float]:
        return _box([rotate(*c, angle) for c in _corners(self.body)])

    def court_area(self) -> float:
        """Area of the larger courtyard side in mm2, without antenna areas."""
        if self.front_from == "antenna":
            x1, y1, x2, y2 = self.body
            return (x2 - x1 + 0.5) * (y2 - y1 + 0.5)
        return max((sum(map(_area, polys)) for polys in self.courts.values()), default=0.0)


def _area(poly: Poly) -> float:
    return abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(poly, poly[1:] + poly[:1]))) / 2


def _reach(box: Tuple[float, float, float, float], way: Tuple[int, int]) -> float:
    return {(-1, 0): -box[0], (1, 0): box[2], (0, -1): -box[1], (0, 1): box[3]}[way]


def _keeps_parts_out(zone: Any) -> bool:
    return bool(
        zone.GetDoNotAllowFootprints() or zone.GetDoNotAllowPads() or zone.GetDoNotAllowTracks()
    )


def outline_polys(board: Any) -> List[Poly]:
    """The board's outlines in mm, [] when Edge.Cuts holds no closed shape."""
    shape = pcbnew.SHAPE_POLY_SET()
    try:
        ok = board.GetBoardPolygonOutlines(shape, False)
    except TypeError:  # KiCad 8 and 9
        ok = board.GetBoardPolygonOutlines(shape)
    return polys_of(shape) if ok else []


def _cells_of(poly: Poly, cell: float, ox: float, oy: float) -> List[Rect]:
    """The cells *poly* touches, as rectangles. Exact in x, a quarter cell in y."""
    pts = [((x - ox) / cell, (y - oy) / cell) for x, y in poly]
    top, bottom = min(p[1] for p in pts), max(p[1] for p in pts)
    eps = 0.02
    rows: Dict[int, List[Tuple[int, int]]] = {}
    row = math.floor(top + eps)
    while row < bottom - eps:
        spans: List[Tuple[int, int]] = []
        for part in (0.05, 0.35, 0.65, 0.95):
            y = row + part
            cuts = sorted(
                a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
                for a, b in zip(pts, pts[1:] + pts[:1])
                if (a[1] <= y) != (b[1] <= y)
            )
            for x1, x2 in zip(cuts[::2], cuts[1::2]):
                spans.append((math.floor(x1 + eps), math.ceil(x2 - eps)))
        merged: List[Tuple[int, int]] = []
        for a, b in sorted(s for s in spans if s[1] > s[0]):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
            else:
                merged.append((a, b))
        rows[row] = merged
        row += 1
    # Equal rows below each other become one rectangle.
    out: List[Rect] = []
    start: Optional[int] = None
    for r in sorted(rows) + [None]:  # type: ignore[list-item]
        if start is not None and (r is None or rows[r] != rows[start]):
            end = r if r is not None else max(rows) + 1
            out += [(a, start, b, end) for a, b in rows[start]]
            start = None
        if start is None:
            start = r
    return out


class LayoutBoard:
    """The board as bitmaps, the parts on it, and the search for free spots."""

    MARGIN = 12.0  # mm drawn around the outline, for parts over the edge

    def __init__(self, board: Any, outline: Optional[List[Poly]] = None, gap: float = 0.0):
        import numpy as np

        self.np = np
        self.board = board
        self.gap = gap
        self.outline = outline or outline_polys(board)
        self.parts: Dict[str, Part] = {}
        for fp in board.GetFootprints():
            part = Part(fp)
            if part.pads or part.courts:
                name = part.ref
                while name in self.parts:  # two parts with one reference
                    name += "'"
                self.parts[name] = part
        self.on: Dict[str, List[Tuple[str, List[Rect]]]] = {}
        if not self.outline:
            return
        self.box = _box([p for poly in self.outline for p in poly])
        x1, y1, x2, y2 = self.box
        self.cell = 0.05 if (x2 - x1) * (y2 - y1) <= 12000 else 0.1
        self.ox = math.floor((x1 - self.MARGIN) * 10) / 10
        self.oy = math.floor((y1 - self.MARGIN) * 10) / 10
        self.w = math.ceil((x2 + self.MARGIN - self.ox) / self.cell)
        self.h = math.ceil((y2 + self.MARGIN - self.oy) / self.cell)
        self.edge = self._edge_clearance()
        self._draw_board()

    # -- the board itself -------------------------------------------------

    def _edge_clearance(self) -> float:
        try:
            return max(float(self.board.GetDesignSettings().m_CopperEdgeClearance) / NM, 0.2)
        except (AttributeError, TypeError, ValueError):
            return 0.3

    def _blank(self, value: int = 0) -> Any:
        return self.np.full((self.h, self.w), value, dtype=self.np.int16)

    def _add(self, grid: Any, rects: List[Rect], value: int, dx: int = 0, dy: int = 0) -> None:
        for x0, y0, x1, y1 in rects:
            a, b = max(0, y0 + dy), max(0, x0 + dx)
            c, d = max(0, y1 + dy), max(0, x1 + dx)
            grid[a:c, b:d] += value

    def _cells(self, polys: List[Poly]) -> List[Rect]:
        return [r for p in polys for r in _cells_of(p, self.cell, self.ox, self.oy)]

    def _draw_board(self) -> None:
        np = self.np
        inside = self._blank()
        # Draw the outside of each outline, so that a cell the edge cuts counts as outside.
        for poly in self.outline:
            frame = [(self.ox, self.oy), (self.ox + self.w * self.cell, self.oy)]
            frame += [(self.ox + self.w * self.cell, self.oy + self.h * self.cell)]
            frame += [(self.ox, self.oy + self.h * self.cell)]
            out = self._blank()
            for rect in self._outside(poly, frame):
                self._add(out, [rect], 1)
            inside += out == 0
        self.inside = inside > 0
        far = self._shrunk(self.inside, self.edge)
        self.grids: Dict[str, Any] = {
            "occF": self._blank(),
            "occB": self._blank(),
            "partF": (~self.inside).astype(np.int16),
            "partB": (~self.inside).astype(np.int16),
            "padF": (~far).astype(np.int16),
            "padB": (~far).astype(np.int16),
        }
        for z in self.board.Zones():
            if not (z.GetIsRuleArea() and _keeps_parts_out(z)):
                continue
            cells = self._cells(polys_of(z.Outline()))
            for side, layer in zip(SIDES, (pcbnew.F_Cu, pcbnew.B_Cu)):
                if z.IsOnLayer(layer):
                    self._add(self.grids["pad" + side], cells, 1)
                    if z.GetDoNotAllowFootprints():
                        self._add(self.grids["part" + side], cells, 1)

    def _outside(self, poly: Poly, frame: Poly) -> List[Rect]:
        """The cells outside *poly*: the frame with the outline cut out of it."""
        joined = frame + [frame[0], poly[0]] + poly[1:] + [poly[0], frame[0]]
        return _cells_of(joined, self.cell, self.ox, self.oy)

    def _shrunk(self, inside: Any, by: float) -> Any:
        """*inside* without the cells closer than *by* to the outside (square distance)."""
        n = math.ceil(by / self.cell - 1e-6)
        if n <= 0:
            return inside
        table = self._table((~inside).astype(self.np.int16))
        pad = self.np.pad(table, n, mode="edge")
        k = 2 * n + 1
        near = pad[k:, k:] - pad[:-k, k:] - pad[k:, :-k] + pad[:-k, :-k]
        return near[: self.h, : self.w] == 0

    def _table(self, grid: Any) -> Any:
        t = self.np.zeros((grid.shape[0] + 1, grid.shape[1] + 1), dtype=self.np.int32)
        self.np.cumsum(self.np.cumsum(grid, axis=0), axis=1, out=t[1:, 1:])
        return t

    # -- parts ------------------------------------------------------------

    def _masks(self, part: Part, angle: float, fine: Optional[Point] = None) -> Dict[str, Any]:
        """Rectangles of *part* about its origin, for drawing and for testing."""
        key = ("masks", angle, fine, self.gap)
        if key in part._cache:
            return part._cache[key]
        fx, fy = fine or (0.0, 0.0)

        def cells(polys: List[Poly], grow: float = 0.0) -> List[Rect]:
            turned = [[(x + fx, y + fy) for x, y in (rotate(*p, angle) for p in q)] for q in polys]
            rects = [r for q in turned for r in _cells_of(q, self.cell, 0.0, 0.0)]
            g = math.ceil(grow / self.cell - 1e-6) if grow else 0
            return [(a - g, b - g, c + g, d + g) for a, b, c, d in rects]

        draw: List[Tuple[str, List[Rect]]] = []
        test: List[Tuple[str, List[Rect]]] = []
        edge: List[Tuple[str, List[Rect]]] = []
        for side, polys in part.courts.items():
            draw.append(("occ" + side, cells(polys)))
            test.append(("occ" + side, cells(polys, self.gap)))
            edge.append(("part" + side, cells(polys)))
        for side, polys in part.keepouts.items():
            if polys:
                draw.append(("occ" + side, cells(polys)))
                test.append(("occ" + side, cells(polys)))
        for side in SIDES:
            here = [p for p in part.pads if p.through or side == part.side]
            if here:
                test.append(("pad" + side, cells([_corners(p.box) for p in here])))
            drilled = [p for p in part.pads if p.through and side not in part.courts]
            if drilled:
                boxes = [_corners(p.box) for p in drilled]
                draw.append(("occ" + side, cells(boxes, 0.2)))
                test.append(("occ" + side, cells(boxes, 0.2)))
        part._cache[key] = {"draw": draw, "test": test, "inside": test + edge}
        return part._cache[key]

    def put(self, name: str) -> None:
        """Draw a part where it is, so that others keep clear of it."""
        self.lift(name)
        part = self.parts[name]
        cx, cy = (part.x - self.ox) / self.cell, (part.y - self.oy) / self.cell
        ix, iy = round(cx), round(cy)
        fine = ((cx - ix) * self.cell, (cy - iy) * self.cell)
        exact = abs(fine[0]) < 1e-4 and abs(fine[1]) < 1e-4
        drawn = []
        for grid, rects in self._masks(part, part.angle, None if exact else fine)["draw"]:
            moved = [(a + ix, b + iy, c + ix, d + iy) for a, b, c, d in rects]
            self._add(self.grids[grid], moved, 1)
            drawn.append((grid, moved))
        self.on[name] = drawn

    def lift(self, name: str) -> None:
        for grid, rects in self.on.pop(name, []):
            self._add(self.grids[grid], rects, -1)

    def move(self, name: str, x: float, y: float, angle: float) -> None:
        part = self.parts[name]
        part.x, part.y, part.angle = round(x, 4), round(y, 4), angle % 360
        self.put(name)

    def touches_board(self, part: Part) -> bool:
        """Whether the part's pads or body lie at least partly on the board."""
        x1, y1, x2, y2 = part.body_box(part.angle)
        bx1, by1, bx2, by2 = self.box
        return part.x + x2 > bx1 and part.x + x1 < bx2 and part.y + y2 > by1 and part.y + y1 < by2

    def free(self, part: Part, angle: float, xs: Any, ys: Any, over_edge: bool = False) -> Any:
        """Boolean array [y, x]: may *part* sit at these positions (mm)?"""
        np = self.np
        ix = np.rint((np.asarray(xs) - self.ox) / self.cell).astype(np.int64)
        iy = np.rint((np.asarray(ys) - self.oy) / self.cell).astype(np.int64)
        ok = np.ones((len(iy), len(ix)), dtype=bool)
        if not len(ix) or not len(iy):
            return ok
        by_grid: Dict[str, List[Rect]] = {}
        for grid, rects in self._masks(part, angle)["test" if over_edge else "inside"]:
            by_grid.setdefault(grid, []).extend(rects)
        for grid, rects in by_grid.items():
            x_lo = max(0, int(ix.min()) + min(r[0] for r in rects))
            y_lo = max(0, int(iy.min()) + min(r[1] for r in rects))
            x_hi = min(self.w, int(ix.max()) + max(r[2] for r in rects))
            y_hi = min(self.h, int(iy.max()) + max(r[3] for r in rects))
            if x_hi <= x_lo or y_hi <= y_lo:
                if not over_edge and grid[:3] != "occ":
                    ok[:] = False
                continue
            t = self._table(self.grids[grid][y_lo:y_hi, x_lo:x_hi])
            for x0, y0, x1, y1 in rects:
                a = np.clip(ix + x0 - x_lo, 0, x_hi - x_lo)
                b = np.clip(ix + x1 - x_lo, 0, x_hi - x_lo)
                c = np.clip(iy + y0 - y_lo, 0, y_hi - y_lo)[:, None]
                d = np.clip(iy + y1 - y_lo, 0, y_hi - y_lo)[:, None]
                ok &= (t[d, b] - t[c, b] - t[d, a] + t[c, a]) == 0
        return ok

    # -- looking for a spot -----------------------------------------------

    def net_points(self, net: str, without: str) -> List[Tuple[float, float, float, float]]:
        """Pads of *net* on parts that are on the board: (x, y, half width, half height)."""
        out = []
        for name in self.on:
            if name == without:
                continue
            p = self.parts[name]
            if any(q.net == net for q in p.pads):
                for pad, cx, cy, hw, hh in p.pads_at(p.angle):
                    if pad.net == net:
                        out.append((p.x + cx, p.y + cy, hw, hh))
        return out

    def best(
        self,
        name: str,
        angles: Sequence[float],
        cost: Any,
        window: Tuple[float, float, float, float],
        step: float = 0.1,
        over_edge: bool = False,
    ) -> Optional[Tuple[float, float, float, float]]:
        """The cheapest free spot: (cost, x, y, angle), or None. ``cost(angle, X, Y)``."""
        np = self.np
        found = None
        part = self.parts[name]
        x1, y1, x2, y2 = window
        xs = np.arange(math.ceil(x1 / step - 1e-6), math.floor(x2 / step + 1e-6) + 1) * step
        ys = np.arange(math.ceil(y1 / step - 1e-6), math.floor(y2 / step + 1e-6) + 1) * step
        if not len(xs) or not len(ys):
            return None
        for angle in angles:
            ok = self.free(part, angle, xs, ys, over_edge)
            if not ok.any():
                continue
            price = np.where(ok, cost(angle, xs[None, :], ys[:, None]), np.inf)
            j, i = np.unravel_index(int(np.argmin(price)), price.shape)
            value = float(price[j, i])
            if found is None or value < found[0] - 1e-6:
                found = (value, round(float(xs[i]), 4), round(float(ys[j]), 4), float(angle))
        return found

    # -- the proof --------------------------------------------------------

    def _placed_courts(self, part: Part) -> Dict[str, Any]:
        out = {}
        for side, polys in part.courts.items():
            shape = pcbnew.SHAPE_POLY_SET()
            for poly in polys:
                shape.NewOutline()
                for p in poly:
                    x, y = rotate(*p, part.angle)
                    shape.Append(int(round((part.x + x) * NM)), int(round((part.y + y) * NM)))
            out[side] = shape
        return out

    def overlaps(self, names: Optional[Sequence[str]] = None) -> List[Tuple[str, str, float]]:
        """Parts whose courtyards share area on one side: (a, b, mm2), by KiCad's polygons."""
        keys = list(self.parts)
        wanted = set(names) if names is not None else set(keys)
        shapes = {k: self._placed_courts(self.parts[k]) for k in keys}
        boxes = {}
        for k in keys:
            part = self.parts[k]
            x1, y1, x2, y2 = part.court_box()
            boxes[k] = (part.x + x1, part.y + y1, part.x + x2, part.y + y2)
        out = []
        for i, a in enumerate(keys):
            for b in keys[i + 1 :]:
                if a not in wanted and b not in wanted:
                    continue
                p, q = boxes[a], boxes[b]
                if p[0] >= q[2] or q[0] >= p[2] or p[1] >= q[3] or q[1] >= p[3]:
                    continue
                for side in set(shapes[a]) & set(shapes[b]):
                    shared = pcbnew.SHAPE_POLY_SET(shapes[a][side])
                    shared.BooleanIntersection(shapes[b][side])
                    area = shared.Area() / 1e12
                    if area > 1e-3:
                        out.append((a, b, area))
                        break
        return out

    def write(self, names: Sequence[str]) -> None:
        """Move the footprints of the board to where their parts are now."""
        for name in names:
            p = self.parts[name]
            p.fp.SetOrientationDegrees(p.angle)
            p.fp.SetPosition(pcbnew.VECTOR2I(int(round(p.x * NM)), int(round(p.y * NM))))


def pad_gap(ax, ay, ahw, ahh, bx, by, bhw, bhh) -> float:
    """Copper gap between two pads (their boxes), 0 when they touch."""
    dx = max(abs(ax - bx) - ahw - bhw, 0.0)
    dy = max(abs(ay - by) - ahh - bhh, 0.0)
    return math.hypot(dx, dy)


def tidy_blocks(
    groups: List[Tuple[str, List[Tuple[Any, Tuple[float, float, float, float]]]]],
    left: Optional[float],
    top: float,
    gap: float = 1.0,
) -> List[Tuple[Any, float, float]]:
    """Lay boxes out in rows, one block per group, the blocks side by side.

    *groups* is ``[(name, [(item, box about the item's origin), ...]), ...]``. With
    *left* None the whole lot is centred on (0, 0). Returns ``[(item, x, y), ...]``.
    """
    out: List[Tuple[Any, float, float]] = []
    x0 = left or 0.0
    bottom = top
    for _name, items in groups:
        if not items:
            continue
        area = sum((b[2] - b[0] + gap) * (b[3] - b[1] + gap) for _, b in items)
        widest = max(b[2] - b[0] for _, b in items)
        width = max(widest, math.sqrt(area) * 1.15)
        x, y, row, right = x0, top, 0.0, x0
        for item, b in sorted(items, key=lambda ib: -(ib[1][3] - ib[1][1])):
            w, h = b[2] - b[0], b[3] - b[1]
            if x > x0 and x + w > x0 + width:
                x, y, row = x0, y + row + gap, 0.0
            px = math.ceil((x - b[0]) * 10 - 1e-6) / 10
            py = math.ceil((y - b[1]) * 10 - 1e-6) / 10
            out.append((item, px, py))
            x = px + b[2] + gap
            row = max(row, py + b[3] - y)
            right = max(right, px + b[2])
        bottom = max(bottom, y + row)
        x0 = right + 4 * gap
    if left is None and out:
        dx, dy = round((x0 - 4 * gap) / 2, 1), round((top + bottom) / 2, 1)
        out = [(i, round(x - dx, 4), round(y - dy, 4)) for i, x, y in out]
    return out
