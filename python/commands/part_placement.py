"""Placement by relation: near a pin, at an edge, at a point (``place_parts``).

The rules say what belongs where; `Placer` finds the coordinates on a `LayoutBoard`.
``suggest_placement`` derives the same rules from the netlist and places through the
same functions.
"""

import logging
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from commands.board_layout import OUTWARD, LayoutBoard, Pad, Part, pad_gap, rotate

logger = logging.getLogger("kicad_interface")

ANGLES = (0.0, 90.0, 180.0, 270.0)
EXAMPLE = (
    '{"ref": "C3", "near": "U2.3"} or {"ref": "J1", "edge": "left"} or {"ref": "H1", "at": [x, y]}'
)


class RuleError(ValueError):
    """A rule that cannot be carried out as written; the text says how to fix it."""


def mm(value: float) -> str:
    return f"{round(value, 2):g}"


def split_pin(text: str) -> Tuple[str, str]:
    for mark in (".", "/", ":"):
        ref, found, pin = str(text).partition(mark)
        if found and ref and pin:
            return ref.strip(), pin.strip()
    raise RuleError(f'"{text}" is not a pin: write it as "U2.3" or "U2.VIN"')


def pin_pads(part: Part, pin: str) -> List[Pad]:
    """The pads of a pin given by number or by name (a name can be on several pads)."""
    pads = [p for p in part.pads if p.number == pin]
    if not pads:
        want = pin.upper()
        pads = [
            p
            for p in part.pads
            if p.name and want in {p.name.upper(), p.name.upper().rsplit("_", 1)[0]}
        ]
    if not pads:
        seen: Dict[str, str] = {}
        for p in part.pads:
            seen.setdefault(p.number, p.name or p.net.rsplit("/", 1)[-1])
        some = ", ".join(f"{n} {name}".strip() for n, name in list(seen.items())[:40] if n)
        raise RuleError(f"{part.ref} has no pin {pin}. Its pins: {some}")
    return pads


class Placer:
    """Puts single parts on a `LayoutBoard`; the spots found are always legal."""

    def __init__(self, layout: LayoutBoard, net_weight: Optional[Any] = None):
        self.lb = layout
        self.np = layout.np
        self.net_weight = net_weight or (lambda net: 1.0)

    # -- prices -----------------------------------------------------------

    def _gap_price(self, X: Any, Y: Any, rel: Sequence[Any], targets: Sequence[Any]) -> Any:
        """Distance from the nearest of the pads *rel* to the nearest of *targets*."""
        np = self.np
        best = None
        for _, cx, cy, hw, hh in rel:
            for tx, ty, tw, th in targets:
                dx = np.maximum(np.abs(X + cx - tx) - hw - tw, 0.0)
                dy = np.maximum(np.abs(Y + cy - ty) - hh - th, 0.0)
                # The centre distance breaks ties between spots with equal gaps.
                d = np.hypot(dx, dy) + 0.02 * np.hypot(X + cx - tx, Y + cy - ty)
                best = d if best is None else np.minimum(best, d)
        return best

    def wire_price(self, name: str) -> Any:
        """Half-perimeter growth of the part's nets, as ``price(angle, X, Y)``."""
        np = self.np
        part = self.lb.parts[name]
        boxes: Dict[str, Tuple[float, float, float, float]] = {}
        for net in {p.net for p in part.pads if p.net}:
            weight = self.net_weight(net)
            pts = self.lb.net_points(net, name) if weight else []
            if pts:
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                boxes[net] = (min(xs), max(xs), min(ys), max(ys))

        def price(angle: float, X: Any, Y: Any) -> Any:
            total = 0.0 * (X + Y)
            for net, (x1, x2, y1, y2) in boxes.items():
                best = None
                for pad, cx, cy, _, _ in part.pads_at(angle):
                    if pad.net != net:
                        continue
                    grow = np.maximum(X + cx - x2, 0) + np.maximum(x1 - X - cx, 0)
                    grow = grow + np.maximum(Y + cy - y2, 0) + np.maximum(y1 - Y - cy, 0)
                    best = grow if best is None else np.minimum(best, grow)
                if best is not None:
                    total = total + self.net_weight(net) * best
            return total

        return price

    # -- near a pin -------------------------------------------------------

    def _target(self, anchor: Part, pads: Sequence[Pad]) -> List[Tuple[float, ...]]:
        wanted = {id(p) for p in pads}
        return [
            (anchor.x + cx, anchor.y + cy, hw, hh)
            for pad, cx, cy, hw, hh in anchor.pads_at(anchor.angle)
            if id(pad) in wanted
        ]

    def near_price(self, name: str, anchor_name: str, pads: Sequence[Pad]) -> Any:
        part, anchor = self.lb.parts[name], self.lb.parts[anchor_name]
        nets = {p.net for p in pads if p.net}
        own = {id(p) for p in part.pads if p.net in nets} or {id(p) for p in part.pads}
        targets = self._target(anchor, pads)
        # The other nets both parts share: a supply capacitor also wants its ground pin.
        shared = []
        for net in {p.net for p in part.pads if p.net} - nets:
            theirs = [p for p in anchor.pads if p.net == net]
            if theirs:
                mine = {id(p) for p in part.pads if p.net == net}
                shared.append((mine, self._target(anchor, theirs)))
        wires = self.wire_price(name)

        def price(angle: float, X: Any, Y: Any) -> Any:
            rel = part.pads_at(angle)
            total = 10 * self._gap_price(X, Y, [r for r in rel if id(r[0]) in own], targets)
            for mine, theirs in shared:
                total = total + self._gap_price(X, Y, [r for r in rel if id(r[0]) in mine], theirs)
            return total + 0.2 * wires(angle, X, Y)

        return price

    def near(
        self,
        name: str,
        anchor_name: str,
        pads: Sequence[Pad],
        angles: Sequence[float] = ANGLES,
        reach: Sequence[float] = (5.0, 12.0, 30.0, 400.0),
    ) -> bool:
        """Put *name* where its pad of the same net is closest to these pads."""
        lb = self.lb
        targets = self._target(lb.parts[anchor_name], pads)
        price = self.near_price(name, anchor_name, pads)
        x1, y1, x2, y2 = lb.parts[name].court_box(0)
        size = max(x2 - x1, y2 - y1) / 2
        for r in reach:
            r += size
            window = (
                max(min(t[0] for t in targets) - r, lb.box[0]),
                max(min(t[1] for t in targets) - r, lb.box[1]),
                min(max(t[0] for t in targets) + r, lb.box[2]),
                min(max(t[1] for t in targets) + r, lb.box[3]),
            )
            found = lb.best(name, angles, price, window, 0.1 if r < 45 else 0.2)
            if found:
                lb.move(name, *found[1:])
                return True
        return False

    def gap_to(self, name: str, anchor_name: str, pads: Sequence[Pad]) -> float:
        """The pad-to-pad gap reached (the nets as in `near_price`)."""
        part, anchor = self.lb.parts[name], self.lb.parts[anchor_name]
        nets = {p.net for p in pads if p.net}
        mine = [r for r in part.pads_at(part.angle) if r[0].net in nets]
        mine = mine or part.pads_at(part.angle)
        return min(
            pad_gap(part.x + cx, part.y + cy, hw, hh, *t)
            for _, cx, cy, hw, hh in mine
            for t in self._target(anchor, pads)
        )

    # -- at an edge -------------------------------------------------------

    def edge_angle(self, part: Part, edge: str) -> float:
        """The rotation that turns the part's front out of the board at *edge*."""
        out = OUTWARD[edge]
        if part.front:
            for a in ANGLES:
                x, y = rotate(*part.front, a)
                if (round(x), round(y)) == out:
                    return a
        x1, y1, x2, y2 = part.body
        lies = x2 - x1 >= y2 - y1  # the long side goes along the edge
        return 0.0 if lies == (out[0] == 0) else 90.0

    def _edge_at(self, edge: str) -> Tuple[int, Any]:
        """(axis along the edge: 0 for x, the board's extent in mm per cell along it)."""
        np = self.np
        ins = self.lb.inside
        along = 1 if OUTWARD[edge][0] else 0
        grid = ins if along else ins.T
        first = grid.argmax(axis=1).astype(float)
        last = grid.shape[1] - grid[:, ::-1].argmax(axis=1).astype(float)
        value = first if edge in ("left", "top") else last
        value[~grid.any(axis=1)] = np.nan
        return along, value * self.lb.cell + (self.lb.ox if along else self.lb.oy)

    def edge_spots(
        self, name: str, edge: str, angle: float, overhang: Optional[float], step: float = 0.1
    ) -> List[Tuple[float, float, float]]:
        """Free spots along an edge as (x, y, distance of the body's middle from the
        middle of the edge, positive to the right or down)."""
        np, lb = self.np, self.lb
        part = lb.parts[name]
        out = OUTWARD[edge]
        along, profile = self._edge_at(edge)
        body = part.body_box(angle)
        antenna = part.front_from == "antenna"
        if overhang is None:
            overhang = part.overhang
        court = part.court_box(angle)
        if part.front is None and overhang <= 0:
            body = court  # a part without a front stays inside with its courtyard
        reach = {(-1, 0): -body[0], (1, 0): body[2], (0, -1): -body[1], (0, 1): body[3]}[out]
        origin = lb.oy if along else lb.ox
        low, high = lb.box[1 if along else 0], lb.box[3 if along else 2]
        a1, a2 = (body[1], body[3]) if along else (body[0], body[2])
        spots = []
        n = np.arange(math.ceil(low / step), math.floor(high / step) + 1) * step
        by_line: Dict[float, List[float]] = {}
        sign = out[0] or out[1]
        for pos in n:
            i = int(round((pos + a1 - origin) / lb.cell))
            j = int(round((pos + a2 - origin) / lb.cell))
            if i < 0 or j > len(profile) or j <= i:
                continue
            span = profile[i:j]
            if np.isnan(span).any():
                continue
            line = float(span.min() if sign > 0 else span.max())
            v = line * sign + overhang - reach  # position along the outward axis
            v = math.ceil(v * 10 - 1e-6) / 10 if antenna else math.floor(v * 10 + 1e-6) / 10
            by_line.setdefault(round(v * sign, 4), []).append(float(pos))
        middle = (low + high) / 2 - (a1 + a2) / 2
        for line, places in by_line.items():
            xs, ys = ([line], places) if along else (places, [line])
            ok = lb.free(part, angle, xs, ys, over_edge=True).reshape(-1)
            for pos, good in zip(places, ok):
                if good:
                    x, y = (line, pos) if along else (pos, line)
                    spots.append((round(x, 4), round(y, 4), pos - middle))
        return spots

    def at_edge(
        self,
        name: str,
        edge: str,
        along: Any = None,
        overhang: Optional[float] = None,
        angle: Optional[float] = None,
        wires: float = 0.0,
        step: float = 0.1,
    ) -> Optional[float]:
        """Put a part at an edge; returns its price, None when there is no room.

        *along* is "center" or mm from the left or top end of the edge to the middle of
        the part. *wires* weighs the net length against staying near that place.
        """
        lb = self.lb
        turn = self.edge_angle(lb.parts[name], edge) if angle is None else float(angle)
        spots = self.edge_spots(name, edge, turn, overhang, step)
        if not spots:
            return None
        length = lb.box[3] - lb.box[1] if OUTWARD[edge][0] else lb.box[2] - lb.box[0]
        want = 0.0 if along in (None, "center", "centre") else float(along) - length / 2
        np = self.np
        price = np.array([abs(s[2] - want) for s in spots]) * (0.15 if wires else 1.0)
        # Not into a rounded corner when the straight part has room.
        lines = [s[0] if OUTWARD[edge][0] else s[1] for s in spots]
        outer = max(lines) if edge in ("right", "bottom") else min(lines)
        price = price + 4 * np.abs(np.array(lines) - outer)
        if wires:
            cost = self.wire_price(name)
            X, Y = np.array([s[0] for s in spots]), np.array([s[1] for s in spots])
            price = price + wires * cost(turn, X, Y)
        k = int(np.argmin(price))
        lb.move(name, spots[k][0], spots[k][1], turn)
        return float(price[k])


# -- place_parts ---------------------------------------------------------------


def _numbers(rule: Dict[str, Any], *keys: str) -> None:
    for k in keys:
        v = rule.get(k)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))):
            raise RuleError(f"{k} must be a number in mm, not {v!r}")


def expand_rules(rules: Any) -> List[Dict[str, Any]]:
    """One checked rule per part, in order."""
    if not isinstance(rules, list) or not rules:
        raise RuleError(f"rules is empty. Give a list such as [{EXAMPLE}]")
    out: List[Dict[str, Any]] = []
    known = {"ref", "refs", "near", "edge", "at", "along", "inset", "overhang", "rotation"}
    known |= {"maxDistance", "side"}
    for rule in rules:
        if not isinstance(rule, dict):
            raise RuleError(f"a rule is an object such as {EXAMPLE}, not {rule!r}")
        refs = list(rule.get("refs") or []) + ([rule["ref"]] if rule.get("ref") else [])
        kinds = [k for k in ("near", "edge", "at") if rule.get(k) is not None]
        if not refs or len(kinds) != 1:
            raise RuleError(
                f"rule {rule} needs ref (or refs) and exactly one of near, edge, at: {EXAMPLE}"
            )
        unknown = sorted(set(rule) - known)
        if unknown:
            raise RuleError(f"rule for {refs[0]}: unknown {', '.join(unknown)}. Known: {known}")
        _numbers(rule, "inset", "overhang", "rotation", "maxDistance")
        if rule.get("edge") is not None and rule["edge"] not in OUTWARD:
            raise RuleError(f"edge {rule['edge']!r}: use left, right, top or bottom")
        if rule.get("side") not in (None, "front", "back"):
            raise RuleError(f"side {rule['side']!r}: use front or back")
        along = rule.get("along")
        if along not in (None, "center", "centre"):
            _numbers(rule, "along")
        for ref in refs:
            out.append({**rule, "ref": str(ref), "kind": kinds[0]})
    twice = {r["ref"] for r in out if sum(o["ref"] == r["ref"] for o in out) > 1}
    if twice:
        raise RuleError(f"{', '.join(sorted(twice))}: more than one rule for the same part")
    return out


def _point(value: Any) -> Tuple[float, float]:
    try:
        if isinstance(value, dict):
            return float(value["x"]), float(value["y"])
        x, y = value
        return float(x), float(y)
    except (KeyError, TypeError, ValueError):
        raise RuleError(f"at {value!r}: write it as [x, y] in mm") from None


def _flip(part: Part, side: Optional[str]) -> bool:
    if side is None or (side == "back") == (part.side == "B"):
        return False
    part.fp.Flip(part.fp.GetPosition(), False)
    part.reload()
    return True


def _in_the_way(lb: LayoutBoard, name: str, targets: Sequence[Any]) -> List[str]:
    """Small parts closer than 2 mm to the pins: they hold the better spots."""
    out = []
    for other in lb.on:
        p = lb.parts[other]
        if other == name or len(p.pads) > 3 or p.court_area() > 15:
            continue
        boxes = [(p.x + cx, p.y + cy, hw, hh) for _, cx, cy, hw, hh in p.pads_at(p.angle)]
        if any(pad_gap(*b, *t) < 2 for b in boxes for t in targets):
            out.append(other)
    return sorted(out)


def spot_text(part: Part) -> str:
    side = "" if part.side == "F" else " back"
    return f"{part.ref} ({mm(part.x)}, {mm(part.y)}) {part.angle:g}°{side}"


def place(board: Any, rules: Any, fixed: Sequence[str] = ()) -> Dict[str, Any]:
    """Carry out the rules on *board*'s footprints. Raises RuleError before any change."""
    steps = expand_rules(rules)
    lb = LayoutBoard(board)
    if not lb.outline:
        raise RuleError(
            "the board has no closed outline (Edge.Cuts). Call setup_board with a size first"
        )
    placer = Placer(lb)
    targets: Dict[str, Any] = {}
    for r in steps:
        part = lb.parts.get(r["ref"])
        if part is None:
            names = ", ".join(sorted(lb.parts)[:60])
            raise RuleError(f"{r['ref']} is not on the board. Parts: {names or 'none'}")
        if r["ref"] in fixed or part.locked:
            why = "in fixed" if r["ref"] in fixed else "locked"
            raise RuleError(f"{r['ref']} is {why} and must not move: leave its rule out")
        if r["kind"] == "at":
            r["at"] = _point(r["at"])
        if r["kind"] == "near":
            ref, pin = split_pin(r["near"])
            if ref == r["ref"] or ref not in lb.parts:
                raise RuleError(f"near {r['near']!r}: {ref} is not another part of the board")
            targets[r["ref"]] = (ref, pin_pads(lb.parts[ref], pin), f"{ref}.{pin}")
    moving = {r["ref"] for r in steps}
    before = {ref: (lb.parts[ref].x, lb.parts[ref].y, lb.parts[ref].angle) for ref in moving}
    for name in lb.parts:
        if name not in moving:
            lb.put(name)
    placed: List[str] = []
    failed: List[str] = []
    notes: List[str] = []
    lines: List[str] = []
    for r in steps:
        ref = r["ref"]
        part = lb.parts[ref]
        flipped = _flip(part, r.get("side"))
        turn = r.get("rotation")
        angles = ANGLES if turn is None else (float(turn) % 360,)
        size = part.court_box(0)
        need = f"{mm(size[2] - size[0])} x {mm(size[3] - size[1])} mm"
        why = ""
        text = ""
        if r["kind"] == "at":
            x, y = r["at"]
            lb.move(ref, x, y, part.angle if turn is None else float(turn))
            if not lb.touches_board(part):
                notes.append(f"{ref} lies outside the outline")
        elif r["kind"] == "near":
            anchor, pads, label = targets[ref]
            if anchor not in lb.on or not lb.touches_board(lb.parts[anchor]):
                why = f"{anchor} is not on the board area yet: place it first"
            elif not placer.near(ref, anchor, pads, angles):
                why = f"no free spot of {need} inside the outline"
            else:
                gap = placer.gap_to(ref, anchor, pads)
                limit = r.get("maxDistance")
                nets = {p.net for p in pads if p.net}
                blockers = _in_the_way(lb, ref, placer._target(lb.parts[anchor], pads))
                hint = f"; closer spots are taken by {', '.join(blockers)}" if blockers else ""
                if limit is not None and gap > float(limit) + 1e-6:
                    lb.lift(ref)
                    why = f"the nearest free spot is {mm(gap)} mm from {label}{hint}"
                else:
                    text = f" {mm(gap)} mm from {label}" + (hint if gap > 2 else "")
                    if not nets & {p.net for p in part.pads}:
                        text += " (they share no net: nearest pad used)"
        else:
            over = r.get("overhang")
            if r.get("inset") is not None:
                over = -float(r["inset"])
            price = placer.at_edge(ref, r["edge"], r.get("along"), over, turn)
            if price is None:
                why = f"no free spot of {need} along the {r['edge']} edge"
            else:
                text = f" at the {r['edge']} edge{edge_note(part, over)}"
                if part.front is None and turn is None:
                    text += "; its front is not known, so this rotation is a guess"
                if r.get("along") is not None and price > 0.3:
                    text += f"; moved {mm(price)} mm along, the wanted place is taken"
        if why:
            if flipped:
                _flip(part, "front" if part.side == "B" else "back")
            part.x, part.y, part.angle = before[ref]
            failed.append(f"{ref}: {why}")
        else:
            placed.append(ref)
            lines.append(spot_text(part) + text)
    over_all = lb.overlaps()
    shared = [f"{a} and {b} ({mm(area)} mm²)" for a, b, area in over_all]
    lb.write([r["ref"] for r in steps])
    tracks = sum(1 for _ in board.GetTracks())
    if tracks and placed:
        notes.append(f"{tracks} tracks and vias stayed where they were: route moved parts again")
    return {
        "placed": placed,
        "failed": failed,
        "overlaps": shared,
        "notes": notes,
        "lines": lines,
        "positions": {n: [lb.parts[n].x, lb.parts[n].y, lb.parts[n].angle] for n in placed},
    }


def edge_note(part: Part, overhang: Optional[float]) -> str:
    over = part.overhang if overhang is None else overhang
    what = "antenna end" if part.front_from == "antenna" else "front"
    if over > 0.05:
        return f", {what} {mm(over)} mm over it"
    if over < -0.05:
        return f", {mm(-over)} mm inside"
    return f", {what} flush with it" if part.front else ""


def place_parts(board: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """The place_parts command on a loaded board; the caller saves it."""
    dry = bool(params.get("dryRun", False))
    try:
        done = place(board, params.get("rules"), list(params.get("fixed") or []))
    except RuleError as exc:
        text = f"FAILED, nothing changed: {exc}"
        return {"success": False, "message": str(exc), "text": text}
    total = len(done["placed"]) + len(done["failed"])
    head = (
        f"{'Preview, nothing saved: ' if dry else ''}{len(done['placed'])} of {total} parts placed"
    )
    head += f", {len(done['overlaps'])} courtyard overlaps on the board."
    lines = [head, *done["lines"]]
    lines += [f"NOT placed (left where it was) {f}" for f in done["failed"]]
    if done["overlaps"]:
        lines.append(f"Overlaps ({len(done['overlaps'])}): " + "; ".join(done["overlaps"][:30]))
        if len(done["overlaps"]) > 30:
            lines.append(f"... {len(done['overlaps']) - 30} more: check_courtyard_overlaps")
    lines += [f"Note: {n}" for n in done["notes"]]
    success = bool(done["placed"])
    out = {"success": success, "dryRun": dry, "message": head, "text": "\n".join(lines)}
    out.update({k: done[k] for k in ("placed", "failed", "overlaps", "positions")})
    return out
