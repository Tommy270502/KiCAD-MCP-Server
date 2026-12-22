"""A legal first placement derived from the netlist (``suggest_placement``).

1. `derive_relations` reads what belongs together: a supply capacitor to the supply pin
   it serves, a divider to the feedback pin, a bootstrap capacitor between its two pins,
   the inductor to the switch pin, a pull-up to its pin, a crystal to the oscillator,
   connectors and antennas to the edge.
2. `arrange` places fixed parts, antennas, connectors, chips (with room for their small
   parts) and then the small parts, each through `Placer`, as ``place_parts`` does.
3. A few arrangements (other edges, other chip spots) compete by relation distances and
   net length; the best one is improved part by part. Every move goes to a free spot, so
   no step can create an overlap.
"""

import itertools
import math
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from commands.board_layout import OUTWARD, LayoutBoard, Pad, Part
from commands.part_placement import ANGLES, Placer, mm

_GROUND = re.compile(r"^(A|D|P|S)?(GND|VSS|EARTH|0V)([A-Z]?|_.*|\d*)$", re.I)
_RAIL = re.compile(
    r"^([+-]\d.*|V(CC|DD|BUS|IN|BAT|SYS|OUT|REF|EE|PP|M)\w*|\d+V\d*\w*|\+?BATT?\+?)$", re.I
)
_SUPPLY_PIN = re.compile(r"^(P|A|D)?(VIN|VDD|VCC|VBAT|VSYS|VBUS|VM|VS|IN|3V3|5V|V\+)", re.I)
_OUT_PIN = re.compile(r"^(VOUT|OUT|VO|VREG|VCAP|VREF)", re.I)
_FEEDBACK = re.compile(r"^(V?FB\d?|ADJ|SENSE|VSENSE)", re.I)
_BOOT = re.compile(r"^(BOOT|BST|CB|VBST)", re.I)


def last_name(net: str) -> str:
    return net.rsplit("/", 1)[-1]


def is_ground(net: str) -> bool:
    return bool(_GROUND.match(last_name(net)))


class Relation:
    """One reason why a part goes where it goes."""

    __slots__ = ("ref", "anchor", "pads", "label", "why", "rank")

    def __init__(self, ref, anchor, pads, label, why, rank):
        self.ref, self.anchor, self.pads = ref, anchor, pads
        self.label, self.why, self.rank = label, why, rank


def _kind(part: Part) -> str:
    letters = re.match(r"[A-Za-z]*", part.ref)
    prefix = (letters.group(0) if letters else "").upper()
    if part.front_from == "antenna":
        return "antenna"
    if re.search(r"crystal|oscillator|resonator", part.lib, re.I) or prefix in ("Y", "XTAL"):
        return "crystal"
    if not any(p.net for p in part.pads) or prefix in ("H", "MH", "FID"):
        return "mechanical"
    if part.is_connector:
        return "connector"
    nets = {p.net for p in part.pads if p.net}
    if prefix in ("U", "IC") or (len(part.pads) > 4 and len(nets) > 3):
        return "chip"
    return {"C": "capacitor", "L": "inductor"}.get(prefix, "small")


class Netlist:
    """Who is connected to what, with pads told apart by what they are for."""

    def __init__(self, parts: Dict[str, Part], power_nets: Sequence[str] = ()):
        self.parts = parts
        self.kind = {name: _kind(p) for name, p in parts.items()}
        self.pins: Dict[str, List[Tuple[str, Pad]]] = {}
        for name, part in parts.items():
            for pad in part.pads:
                if pad.net:
                    self.pins.setdefault(pad.net, []).append((name, pad))
        named = set(power_nets)
        self.rails: Set[str] = {
            net
            for net, pins in self.pins.items()
            if not is_ground(net)
            and (
                net in named
                or last_name(net) in named
                or _RAIL.match(last_name(net))
                or any(p.type.startswith("power_") for _, p in pins)
            )
        }

    def degree(self, net: str) -> int:
        return len(self.pins.get(net, []))

    def on(self, net: str, *kinds: str) -> List[Tuple[str, Pad]]:
        return [(n, p) for n, p in self.pins.get(net, []) if self.kind[n] in kinds]

    def is_switcher_net(self, net: str) -> bool:
        """The inductor side of a converter: a chip pin and an inductor on one net."""
        return bool(self.on(net, "inductor") and self.on(net, "chip"))


def _same_pin(part: Part, pad: Pad) -> List[Pad]:
    return [p for p in part.pads if p.number == pad.number and p.net == pad.net]


def _label(part: Part, pad: Pad) -> str:
    name = pad.name.split("/")[0] if pad.name else ""
    return f"{part.ref}.{pad.number}" + (f" {name}" if name and name != pad.number else "")


def _natural(name: str) -> List[Any]:
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"(\d+)", name) if t]


def derive_relations(net: Netlist, movable: Sequence[str]) -> List[Relation]:
    """At most one relation per small part, in the order they should be placed."""
    parts = net.parts
    load: Dict[Tuple[str, str], int] = {}
    out: List[Relation] = []

    def relate(name: str, anchor: str, pad: Pad, why: str, rank: float) -> None:
        load[(anchor, pad.number)] = load.get((anchor, pad.number), 0) + 1
        pads = _same_pin(parts[anchor], pad)
        out.append(Relation(name, anchor, pads, _label(parts[anchor], pad), why, rank))

    def supply(name: str, rail: str) -> bool:
        """A capacitor from a supply to ground: to the supply pin that needs it most."""
        here = parts[name].sheet
        best: Optional[Tuple[float, str, Pad, str]] = None
        for other, pad in net.on(rail, "chip", "antenna", "inductor", "connector"):
            kind = net.kind[other]
            if kind == "inductor":
                far = [p.net for p in parts[other].pads if p.net and p.net != rail]
                if not any(net.is_switcher_net(n) for n in far):
                    continue
                price, why = 0.1, "output capacitor of the converter"
            elif kind == "connector":
                price, why = 2.0, "supply at the connector"
            elif pad.type == "power_in" or _SUPPLY_PIN.match(pad.name):
                price, why = 0.0, "supply pin"
            elif pad.type == "power_out" or _OUT_PIN.match(pad.name):
                price, why = 0.0, "regulator output"
            else:
                price, why = (3.0 if pad.name else 1.0), "supply"
            price += 0.0 if parts[other].sheet == here else 1.5
            price += 0.6 * load.get((other, pad.number), 0)
            if best is None or price < best[0]:
                best = (price, other, pad, why)
        if best is None:
            return False
        _, other, pad, why = best
        fast = any(net.is_switcher_net(p.net) for p in parts[other].pads if p.net)
        rank = 0.0 if fast and net.kind[other] == "chip" and why == "supply pin" else 1.5
        relate(name, other, pad, why, 4.0 if why == "supply at the connector" else rank)
        return True

    def signal(name: str) -> bool:
        """To the chip pin on the part's most particular net."""
        nets = {p.net for p in parts[name].pads if p.net and not is_ground(p.net)}
        ranked = sorted(nets, key=lambda n: (n in net.rails, net.degree(n), n))
        chips = ("chip", "antenna")
        first: Tuple[str, ...] = ("crystal",) if net.kind[name] == "capacitor" else ()
        for kinds in (first, chips, ("connector",), ("crystal", "small", "inductor", "capacitor")):
            for n in ranked:
                if n in net.rails and kinds != chips:
                    continue
                found = [(o, p) for o, p in net.on(n, *kinds) if o != name]
                if not found:
                    continue
                here = parts[name].sheet
                found.sort(key=lambda op: (parts[op[0]].sheet != here, op[0]))
                other, pad = found[0]
                why, rank = _purpose(net, name, other, pad, n)
                relate(name, other, pad, why, rank)
                return True
        return False

    small = [m for m in movable if net.kind[m] in ("capacitor", "inductor", "small", "crystal")]
    # Smaller capacitors first: they get the spots closest to the pins.
    for name in sorted(small, key=lambda m: (parts[m].court_area(), _natural(m))):
        nets = {p.net for p in parts[name].pads if p.net}
        rails = [n for n in nets if n in net.rails]
        grounds = [n for n in nets if is_ground(n)]
        if net.kind[name] == "capacitor" and len(rails) == 1 and grounds and len(nets) == 2:
            if supply(name, rails[0]):
                continue
        signal(name)
    return _in_order(out)


def _purpose(net: Netlist, name: str, anchor: str, pad: Pad, on: str) -> Tuple[str, float]:
    kind = net.kind[name]
    pin = pad.name or last_name(on)
    if kind == "inductor":
        return "inductor at its chip pin", 1.0
    if kind == "crystal":
        return "crystal", 1.0
    if net.kind[anchor] == "crystal":
        return "crystal load", 2.0
    if _BOOT.match(pin) and kind == "capacitor":
        return "bootstrap capacitor", 0.5
    if _FEEDBACK.match(pin):
        return "feedback", 3.0
    nets = {p.net for p in net.parts[name].pads if p.net and p.net != on}
    if net.kind[anchor] == "connector":
        return "at its connector pin", 4.0
    if kind == "small" and any(n in net.rails for n in nets):
        return "pull-up", 5.0
    if kind == "small" and any(is_ground(n) for n in nets):
        return "pull-down", 5.0
    return ("signal", 5.0) if net.kind[anchor] in ("chip", "antenna") else ("chain", 7.0)


def _in_order(relations: List[Relation]) -> List[Relation]:
    """By rank, but never before the part it is anchored to; circles are cut."""
    todo = sorted(relations, key=lambda r: r.rank)
    waiting = {r.ref for r in todo}
    done: List[Relation] = []
    while todo:
        ready = next((r for r in todo if r.anchor not in waiting), None)
        if ready is None:
            # A circle: the first part of it is placed freely, the rest follows it.
            cut = todo.pop(0)
            waiting.discard(cut.ref)
            continue
        todo.remove(ready)
        waiting.discard(ready.ref)
        done.append(ready)
    return done


class AutoPlacer:
    def __init__(
        self,
        layout: LayoutBoard,
        movable: Sequence[str],
        power_nets: Sequence[str] = (),
        power_weight: float = 1.0,
        angles: Sequence[float] = ANGLES,
        seconds: float = 6.0,
    ):
        self.lb = layout
        self.angles = tuple(angles)
        self.movable = list(movable)
        self.net = Netlist(layout.parts, power_nets)
        named = {n for n in self.net.rails if last_name(n) in power_nets or n in power_nets}

        def weight(net: str) -> float:
            if is_ground(net):
                return 0.0
            return power_weight if net in named else 1.0

        self.placer = Placer(layout, weight)
        self.relations = derive_relations(self.net, self.movable)
        self.started = time.monotonic()
        self.deadline = self.started + seconds
        related = {r.ref for r in self.relations}
        self.groups: Dict[str, List[str]] = {
            k: [] for k in ("antenna", "connector", "chip", "mechanical", "other")
        }
        for name in self.movable:
            kind = self.net.kind[name]
            if name not in related:
                self.groups[kind if kind in self.groups else "other"].append(name)
        area = {n: layout.parts[n].court_area() for n in self.movable}
        for names in self.groups.values():
            names.sort(key=lambda n: (-area[n], _natural(n)))
        # Parts without a relation can still carry others, which then have to wait for them.
        self.late = set(self.groups["other"])
        for r in self.relations:
            if r.anchor in self.late:
                self.late.add(r.ref)
        self.edges: Dict[str, str] = {}

    # -- one arrangement --------------------------------------------------

    def _needs(self, chip: str) -> float:
        """Courtyard area of the parts that will stand around *chip*."""
        near = {chip}
        for r in self.relations:
            if r.anchor in near:
                near.add(r.ref)
        return sum(self.lb.parts[n].court_area() for n in near - {chip})

    def _at_edge(self, name: str, choice: int) -> bool:
        """The *choice*-th best edge for a connector or an antenna."""
        lb, part = self.lb, self.lb.parts[name]
        first = not any(self.lb.net_points(p.net, name) for p in part.pads if p.net)
        ranked = []
        for edge in OUTWARD:
            price = self.placer.at_edge(name, edge, wires=1.0, step=0.5)
            if price is not None:
                if first:  # nothing to be near to yet: the shorter edge keeps more room
                    x1, y1, x2, y2 = lb.box
                    price += 0.1 * ((y2 - y1) if OUTWARD[edge][0] else (x2 - x1))
                ranked.append((price, edge))
                lb.lift(name)
        if not ranked:
            return False
        ranked.sort()
        edge = ranked[min(choice, len(ranked) - 1)][1]
        if self.placer.at_edge(name, edge, wires=1.0) is None:
            return False
        self.edges[name] = edge
        return True

    def _chip(self, name: str, choice: int) -> bool:
        """The *choice*-th best spot for a chip, with room around it when there is some."""
        np, lb = self.lb.np, self.lb
        wires = self.placer.wire_price(name)
        x1, y1, x2, y2 = lb.parts[name].court_box(0)
        w, h = x2 - x1, y2 - y1
        need = 1.8 * self._needs(name)
        halo = (-(w + h) + math.sqrt((w + h) ** 2 + 4 * need)) / 4 if need else 0.0
        gap, middle = lb.gap, ((lb.box[0] + lb.box[2]) / 2, (lb.box[1] + lb.box[3]) / 2)
        step = 0.5 if (lb.box[2] - lb.box[0]) < 120 else 1.0
        spots: List[Tuple[float, float]] = []

        def price(angle: float, X: Any, Y: Any) -> Any:
            total = wires(angle, X, Y) + 0.02 * np.hypot(X - middle[0], Y - middle[1])
            for sx, sy in spots:
                total = total + 1e4 * (np.hypot(X - sx, Y - sy) < 6.0)
            return total

        for room in (halo, halo / 2, 0.0):
            found = None
            lb.gap = gap + round(room, 1)
            spots.clear()
            for _ in range(choice + 1):
                got = lb.best(name, self.angles, price, lb.box, step)
                if got is None or (found and got[0] >= 1e4):
                    break
                found = got
                spots.append((got[1], got[2]))
            lb.gap = gap
            if found:
                lb.move(name, *found[1:])
                return True
        spots.clear()
        found = lb.best(name, self.angles, price, lb.box, 0.1)
        if found:
            lb.move(name, *found[1:])
        return bool(found)

    def _mechanical(self, name: str) -> bool:
        """Holes and markers go to the free corners."""
        np, lb = self.lb.np, self.lb
        x1, y1, x2, y2 = lb.box
        corners = [(x1, y1), (x2, y1), (x1, y2), (x2, y2)]
        used = [(lb.parts[n].x, lb.parts[n].y) for n in lb.on if self.net.kind[n] == "mechanical"]
        free = [c for c in corners if all(math.dist(c, u) > 12 for u in used)] or corners

        def price(_angle: float, X: Any, Y: Any) -> Any:
            best = np.hypot(X - free[0][0], Y - free[0][1])
            for cx, cy in free[1:]:
                best = np.minimum(best, np.hypot(X - cx, Y - cy))
            return best

        found = lb.best(name, (lb.parts[name].angle,), price, lb.box, 0.5)
        if found:
            lb.move(name, *found[1:])
        return bool(found)

    def _anywhere(self, name: str) -> bool:
        found = self.lb.best(name, self.angles, self.placer.wire_price(name), self.lb.box, 0.2)
        if found:
            self.lb.move(name, *found[1:])
        return bool(found)

    def arrange(self, choices: Tuple[int, int, int]) -> List[str]:
        """Place everything anew; returns the parts that found no room."""
        lb = self.lb
        for name in self.movable:
            lb.lift(name)
        self.edges = {}
        lost: List[str] = []
        edge_parts = self.groups["antenna"] + self.groups["connector"]
        for i, name in enumerate(edge_parts):
            if not self._at_edge(name, choices[i] if i < 2 else 0) and not self._anywhere(name):
                lost.append(name)
        lost += [n for n in self.groups["mechanical"] if not self._mechanical(n)]
        for i, name in enumerate(self.groups["chip"]):
            if not self._chip(name, choices[2] if i == 0 else 0):
                lost.append(name)
        for r in [r for r in self.relations if r.anchor not in self.late]:
            self._related(r, lost)
        lost += [n for n in self.groups["other"] if not self._anywhere(n)]
        for r in [r for r in self.relations if r.anchor in self.late]:
            self._related(r, lost)
        return lost

    def _related(self, r: Relation, lost: List[str]) -> None:
        ok = r.anchor in self.lb.on and self.placer.near(r.ref, r.anchor, r.pads, self.angles)
        if not ok and not self._anywhere(r.ref):
            lost.append(r.ref)

    # -- comparing and improving ------------------------------------------

    def gap(self, r: Relation) -> float:
        return self.placer.gap_to(r.ref, r.anchor, r.pads)

    def price(self, lost: Sequence[str] = ()) -> float:
        total = 1e4 * len(lost)
        for r in self.relations:
            if r.ref in self.lb.on and r.anchor in self.lb.on:
                total += (4.0 if r.rank < 4 else 1.5) * max(self.gap(r) - 0.5, 0.0)
        return total + self.net_length()

    def net_length(self, with_ground: bool = False) -> float:
        """Half-perimeter of every net, the usual estimate of the track length in mm."""
        total = 0.0
        for net, pins in self.net.pins.items():
            if len(pins) < 2 or (is_ground(net) and not with_ground):
                continue
            xs, ys = [], []
            for name in {n for n, _ in pins}:
                p = self.lb.parts[name]
                for pad, cx, cy, _, _ in p.pads_at(p.angle):
                    if pad.net == net:
                        xs.append(p.x + cx)
                        ys.append(p.y + cy)
            total += max(xs) - min(xs) + max(ys) - min(ys)
        return total

    def _place_of(self, name: str) -> Tuple[float, float, float]:
        p = self.lb.parts[name]
        return p.x, p.y, p.angle

    def state(self) -> Dict[str, Tuple[float, float, float]]:
        return {n: self._place_of(n) for n in self.movable}

    def restore(self, state: Dict[str, Tuple[float, float, float]], lost: Sequence[str]) -> None:
        for name in self.movable:
            self.lb.lift(name)
        for name, place in state.items():
            if name in lost:
                p = self.lb.parts[name]
                p.x, p.y, p.angle = place
            else:
                self.lb.move(name, *place)

    def _shift_groups(self) -> bool:
        """Move a chip together with its small parts when that shortens the nets."""
        lb = self.lb
        moved = False
        for chip in self.groups["chip"]:
            group = [chip]
            for r in self.relations:
                if r.anchor in group:
                    group.append(r.ref)
            for step in (3.0, 1.0, 0.5):
                for dx, dy in ((step, 0.0), (-step, 0.0), (0.0, step), (0.0, -step)):
                    if time.monotonic() > self.deadline:
                        return moved
                    before = self.price()
                    old = {n: self._place_of(n) for n in group}
                    for n in group:
                        lb.lift(n)
                    fits = all(
                        lb.free(lb.parts[n], a, [x + dx], [y + dy]).all()
                        for n, (x, y, a) in old.items()
                    )
                    if fits:
                        for n, (x, y, a) in old.items():
                            lb.move(n, x + dx, y + dy, a)
                        if self.price() < before - 0.05:
                            moved = True
                            continue
                        for n in group:
                            lb.lift(n)
                    for n, place in old.items():
                        lb.move(n, *place)
        return moved

    def _retry(self, name: str, again: Any) -> bool:
        """Place one part anew; keep the new spot only when it is better."""
        place, before = self._place_of(name), self.price()
        self.lb.lift(name)
        again()
        if name in self.lb.on and self.price() < before - 0.05:
            return True
        self.lb.move(name, *place)
        return False

    def improve(self, passes: int = 3) -> None:
        for _ in range(passes):
            changed = self._shift_groups()
            for name in self.groups["connector"]:
                edge = self.edges.get(name)
                if edge:
                    changed |= self._retry(
                        name, lambda n=name, e=edge: self.placer.at_edge(n, e, wires=1.0)
                    )
            for r in self.relations:
                if time.monotonic() > self.deadline:
                    return
                changed |= self._retry(
                    r.ref, lambda r=r: self.placer.near(r.ref, r.anchor, r.pads, self.angles)
                )
            if not changed:
                return

    def run(self, passes: int = 3) -> List[str]:
        """The best arrangement found in the time given; returns the parts left out."""
        n_edge = len(self.groups["antenna"] + self.groups["connector"])
        ranges = (range(4 if n_edge else 1), range(4 if n_edge > 1 else 1))
        chips = range(4 if self.groups["chip"] else 1)
        tries = sorted(itertools.product(*ranges, chips), key=lambda c: (sum(c), c))
        best: Optional[Tuple[float, Any, List[str], Dict[str, str]]] = None
        stop = self.started + (self.deadline - self.started) * 0.6
        for choices in tries:
            lost = self.arrange(choices)
            price = self.price(lost)
            if best is None or price < best[0] - 1e-6:
                best = (price, self.state(), lost, dict(self.edges))
            if time.monotonic() > stop:
                break
        assert best is not None
        _, state, lost, self.edges = best
        self.restore(state, lost)
        if not lost:
            self.improve(passes)
        return lost

    def room_text(self) -> str:
        """How the parts' area compares with the board's, when something did not fit."""
        lb = self.lb
        need = sum(p.court_area() for p in lb.parts.values())
        have = float(lb.inside.sum()) * lb.cell**2
        text = f"The parts' courtyards take {need:.0f} mm², the board has {have:.0f} mm²"
        wanted = need * 1.3
        if wanted <= have:
            return text + ", but no free spot of the right shape is left"
        x1, y1, x2, y2 = lb.box
        grow = math.sqrt(wanted / max(have, 1.0))
        size = f"{math.ceil((x2 - x1) * grow)} x {math.ceil((y2 - y1) * grow)} mm"
        return f"{text}: about {wanted - have:.0f} mm² are missing, {size} would do"

    def relation_lines(self) -> List[str]:
        lines = [f"{name} at the {edge} edge" for name, edge in self.edges.items()]
        for r in self.relations:
            lines.append(f"{r.ref} near {r.label}: {mm(self.gap(r))} mm ({r.why})")
        return lines
