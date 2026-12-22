"""The circuit blocks of ``place_block``: what each one holds and where it is drawn.

All blocks share one vertical raster, so blocks placed side by side at the same height
line up: heading at HEAD, supply line at RAIL, every ground symbol at GND. Lengths are
mm on KiCad's 1.27 mm grid; y grows downwards. ``circuit_blocks`` moves the finished
drawing to its place, writes it and checks it.

A block function declares which pins belong to which net (``join``). That list is the
block's own net list, and KiCad's netlist has to agree with it afterwards.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from commands.circuit_facts import VREF, number, voltage_of
from commands.circuit_model import clean_name, kid, kids, parse, value_of

HEAD, RAIL, GND = 66.04, 81.28, 119.38
Point = Tuple[float, float]


class BlockError(Exception):
    """The call cannot be carried out; the text goes to the caller."""


def r2(value: float) -> float:
    return round(value, 2)


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #

_E96 = [round(10 ** (i / 96), 2) for i in range(96)]
_E12 = [1.0, 1.2, 1.5, 1.8, 2.2, 2.7, 3.3, 3.9, 4.7, 5.6, 6.8, 8.2]


def nearest(value: float, series: List[float] = _E96) -> float:
    decade = 10 ** math.floor(math.log10(value))
    return min((s * d for d in (decade, decade * 10) for s in series), key=lambda v: abs(v - value))


def ohms(value: float) -> str:
    for scale, unit in ((1e6, "M"), (1e3, "k")):
        if value >= scale:
            return f"{round(value / scale, 3):g}{unit}"
    return f"{round(value, 2):g}"


def volts(value: Any, what: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*[Vv]?\s*", str(value))
    if not m or float(m.group(1)) <= 0:
        raise BlockError(f"{what}: {value!r} is not a voltage; write for example 3.3")
    return float(m.group(1))


def ohm_value(value: Any, what: str) -> float:
    found = number(str(value))
    if not found:
        raise BlockError(f"{what}: {value!r} is not a resistor value; write for example 22.1k")
    return found


def supply_name(value: float) -> str:
    """3.3 -> +3V3, 5 -> +5V."""
    whole, _, rest = f"{value:g}".partition(".")
    return f"+{whole}V{rest}"


def table_vref(symbol: str) -> Optional[float]:
    for pattern, value in VREF:
        if re.search(pattern, symbol, re.I):
            return value
    return None


# --------------------------------------------------------------------------- #
# Symbols
# --------------------------------------------------------------------------- #


@dataclass
class SymbolPin:
    num: str
    name: str
    type: str
    x: float
    y: float
    side: str  # L, R, T or B: the side of the symbol it leaves on
    hidden: bool


@dataclass
class Symbol:
    lib_id: str
    block: str
    prefix: str
    footprint: str
    description: str
    pins: List[SymbolPin]

    def named(self, pattern: str) -> List[SymbolPin]:
        return [
            p
            for p in self.pins
            if re.fullmatch(pattern, clean_name(p.name).replace("~", "").upper())
        ]


def read_symbol(lib_id: str, block: str) -> Symbol:
    tree = parse(block)
    props = {str(p[1]): str(p[2]) for p in kids(tree, "property") if len(p) > 2}
    pins: List[SymbolPin] = []
    for unit in kids(tree, "symbol"):
        m = re.search(r"_(\d+)_(\d+)$", str(unit[1]))
        if m and (int(m.group(1)) > 1 or int(m.group(2)) > 1):
            continue
        for pin in kids(unit, "pin"):
            at = kid(pin, "at") or ["at", "0", "0", "0"]
            angle = int(float(at[3])) % 360 if len(at) > 3 else 0
            hide = kid(pin, "hide")
            pins.append(
                SymbolPin(
                    value_of(pin, "number"),
                    value_of(pin, "name"),
                    str(pin[1]),
                    float(at[1]),
                    float(at[2]),
                    {0: "L", 180: "R", 90: "B", 270: "T"}.get(angle, "?"),
                    "hide" in pin or bool(hide and (len(hide) < 2 or hide[1] == "yes")),
                )
            )
    return Symbol(
        lib_id,
        block,
        props.get("Reference", "U"),
        props.get("Footprint", ""),
        props.get("Description", ""),
        pins,
    )


# --------------------------------------------------------------------------- #
# The drawing
# --------------------------------------------------------------------------- #


@dataclass
class Placed:
    role: str
    symbol: Symbol
    value: str
    footprint: str
    x: float
    y: float
    rot: int
    mirror: bool
    ref: str = ""

    def at(self, pin: SymbolPin) -> Point:
        r = math.radians(self.rot)
        x = pin.x * math.cos(r) - pin.y * math.sin(r)
        y = pin.x * math.sin(r) + pin.y * math.cos(r)
        return r2(self.x + (-x if self.mirror else x)), r2(self.y - y)

    def pin(self, name: str) -> Point:
        """Where a pin ends, by number, or else by name."""
        return self.at(self.find(name)[0])

    def find(self, name: str) -> List[SymbolPin]:
        found = [p for p in self.symbol.pins if p.num == name]
        found = found or [p for p in self.symbol.pins if clean_name(p.name) == name]
        if not found:
            raise BlockError(f"{self.symbol.lib_id} has no pin {name}")
        return found


@dataclass
class PowerMark:
    """A power symbol or a PWR_FLAG."""

    lib_id: str
    value: str
    x: float
    y: float
    rot: int
    ref: str = ""


@dataclass
class LabelMark:
    kind: str
    text: str
    x: float
    y: float
    angle: int


@dataclass
class Port:
    key: str
    net: str
    at: Point


class Sheet:
    """What a block needs to know of the sheet it is drawn on."""

    def symbol(self, lib_id: str) -> Symbol:
        raise NotImplementedError

    def style(self, net: str, supply: bool) -> Tuple[str, str]:
        """``("power", lib_id)``, ``("label", "")`` or ``("global_label", "")``."""
        raise NotImplementedError

    def exists(self, net: str) -> bool:
        raise NotImplementedError

    def driven(self, net: str) -> bool:
        """KiCad already knows a power output on this net."""
        raise NotImplementedError


@dataclass
class Draw:
    sheet: Sheet
    nets: Dict[str, Any]
    values: Dict[str, Any]
    parts: List[Placed] = field(default_factory=list)
    power: List[PowerMark] = field(default_factory=list)
    wires: List[Tuple[Point, Point]] = field(default_factory=list)
    labels: List[LabelMark] = field(default_factory=list)
    marks: List[Point] = field(default_factory=list)
    ports: List[Port] = field(default_factory=list)
    joins: Dict[str, List[Tuple[str, str]]] = field(default_factory=dict)
    names: Dict[str, str] = field(default_factory=dict)
    heading: Tuple[str, float] = ("", 0.0)
    heading_y: float = HEAD
    datasheet: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    # -- arguments ----------------------------------------------------------- #

    def value(self, key: str, default: Any) -> Any:
        given = self.values.get(key)
        return default if given is None or given == "" else given

    def name(self, key: str, default: str, own: bool = False) -> str:
        """The net of a port. *own*: a default that must not meet a net that exists."""
        given = self.nets.get(key)
        if isinstance(given, list):
            raise BlockError(f"nets.{key} takes one net name, not a list")
        name = str(given).strip() if given else ""
        if not name:
            name, n = default, 2
            while own and (self.sheet.exists(name) or name in self.names.values()):
                name, n = f"{default}{n}", n + 1
        self.names[key] = name
        return name

    # -- drawing ------------------------------------------------------------- #

    def part(
        self,
        role: str,
        lib_id: str,
        value: Any,
        x: float,
        y: float,
        rot: int = 0,
        footprint: str = "",
        mirror: bool = False,
    ) -> Placed:
        symbol = self.sheet.symbol(lib_id)
        placed = Placed(
            role, symbol, str(value), footprint or symbol.footprint, r2(x), r2(y), rot, mirror
        )
        self.parts.append(placed)
        return placed

    def res(self, role: str, value: Any, x: float, y: float, rot: int = 0) -> Placed:
        return self.part(role, "Device:R", value, x, y, rot, "Resistor_SMD:R_0603_1608Metric")

    def cap(self, role: str, value: Any, x: float, y: float = 95.25, rot: int = 0) -> Placed:
        big = (number(str(value)) or 0) >= 4.6e-6
        size = "C_0805_2012Metric" if big else "C_0603_1608Metric"
        return self.part(role, "Device:C", value, x, y, rot, f"Capacitor_SMD:{size}")

    def wire(self, *points: Point) -> None:
        for a, b in zip(points, points[1:]):
            a, b = (r2(a[0]), r2(a[1])), (r2(b[0]), r2(b[1]))
            if a == b:
                continue
            if a[0] != b[0] and a[1] != b[1]:
                raise BlockError(f"this symbol does not fit the block (slanted wire {a} to {b})")
            self.wires.append((a, b))

    def join(self, key: str, *pins: Tuple[Placed, str]) -> None:
        """Pins that must end up on the net *key*."""
        for part, name in pins:
            for pin in part.find(name):
                self.joins.setdefault(key, []).append((part.role, pin.num))

    def supply(self, key: str, x: float, y: float, angle: int, port: bool = True) -> None:
        """A power symbol at a line's end, or a label where the net has no such symbol."""
        name = self.names[key]
        style, lib_id = self.sheet.style(name, True)
        if style == "power":
            self.power.append(PowerMark(lib_id, name, r2(x), r2(y), 0))
        else:
            self.labels.append(LabelMark(style, name, r2(x), r2(y), angle))
        if port:
            self.ports.append(Port(key, name, (r2(x), r2(y))))

    def ground(self, x: float, port: bool = False) -> None:
        self.supply("gnd", x, GND, 270, port)

    def port(self, key: str, x: float, y: float, angle: int) -> None:
        """A named line's end that leads out of the block."""
        name = self.names[key]
        style, _ = self.sheet.style(name, False)
        kind = "global_label" if style == "power" else style
        self.labels.append(LabelMark(kind, name, r2(x), r2(y), angle))
        self.ports.append(Port(key, name, (r2(x), r2(y))))

    def tag(self, key: str, x: float, y: float) -> None:
        """The name once more on a line inside the block."""
        name = self.names[key]
        style, _ = self.sheet.style(name, False)
        kind = "global_label" if style == "power" else style
        self.labels.append(LabelMark(kind, name, r2(x), r2(y), 0))

    def flag(self, key: str, x: float, y: float, rot: int = 0) -> bool:
        """A PWR_FLAG, where the net comes from a part without a power output pin."""
        if self.sheet.driven(self.names[key]):
            return False
        self.power.append(PowerMark("power:PWR_FLAG", "PWR_FLAG", r2(x), r2(y), rot))
        return True

    def upright(self, part: Placed, top: float, bottom: float) -> None:
        """Wires from a standing two-pin part up and down to two lines."""
        ends = sorted((part.pin("1"), part.pin("2")), key=lambda p: p[1])
        self.wire((part.x, top), ends[0])
        self.wire(ends[1], (part.x, bottom))


# --------------------------------------------------------------------------- #
# Blocks
# --------------------------------------------------------------------------- #


def _strings(value: Any, what: str) -> List[str]:
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    if not isinstance(value, list) or not all(str(v).strip() for v in value) or not value:
        raise BlockError(f'{what} takes a list, for example ["100n", "10u"]')
    return [str(v).strip() for v in value]


def decoupling(d: Draw) -> None:
    caps = _strings(d.value("caps", ["100n", "10u"]), "values.caps")
    if len(caps) > 12:
        raise BlockError("values.caps: at most 12 capacitors in one group")
    d.name("supply", "+3V3")
    d.name("gnd", "GND")
    x0 = 12.7
    for i, value in enumerate(caps):
        x = x0 + 12.7 * i
        c = d.cap(f"c{i + 1}", value, x)
        d.upright(c, RAIL, GND)
        if i:
            d.wire((x - 12.7, RAIL), (x, RAIL))
        d.ground(x, port=i == 0)
        d.join("supply", (c, "1"))
        d.join("gnd", (c, "2"))
    d.supply("supply", x0, RAIL, 180)
    d.heading = (f"{d.names['supply']} decoupling", x0 - 5.08)
    d.datasheet.append("capacitor values and count: one 100 nF per supply pin is the usual start")


def _divider(d: Draw, r1: Any, r2_: Any, cff: Any = None) -> None:
    x = 12.7
    top, bottom = d.res("r1", r1, x, 88.9), d.res("r2", r2_, x, 109.22)
    d.upright(top, RAIL, 99.06)
    d.upright(bottom, 99.06, GND)
    d.supply("top", x, RAIL, 0)
    d.ground(x, port=True)
    d.join("top", (top, "1"))
    d.join("out", (top, "2"), (bottom, "1"))
    d.join("gnd", (bottom, "2"))
    end = x + 10.16
    if cff:
        c = d.cap("cff", cff, x + 12.7, 88.9)
        d.upright(c, RAIL, 99.06)
        d.wire((x, RAIL), (x + 12.7, RAIL))
        d.join("top", (c, "1"))
        d.join("out", (c, "2"))
        end = x + 20.32
    d.wire((x, 99.06), (end, 99.06))
    d.port("out", end, 99.06, 0)


def divider(d: Draw) -> None:
    d.name("top", "+5V")
    d.name("out", "VSENSE", own=True)
    d.name("gnd", "GND")
    r1, r2_ = d.value("r1", "100k"), d.value("r2", "47k")
    _divider(d, r1, r2_)
    d.heading = ("Divider", 7.62)
    a, b = number(str(r1)), number(str(r2_))
    if a and b:
        text = f"Vout = Vtop x r2/(r1+r2) = Vtop x {round(b / (a + b), 4):g}"
        v = voltage_of(d.names["top"])
        d.notes.append(text + (f" = {round(v * b / (a + b), 3):g} V" if v else ""))


def _feedback_values(d: Draw, vref: Optional[float], vout: float) -> Tuple[str, str]:
    lower = str(d.value("r2", "22.1k"))
    upper = d.value("r1", None)
    bottom = ohm_value(lower, "values.r2")
    if vref is None:
        raise BlockError(
            "values.vref is missing: give the reference (feedback) voltage from the regulator's "
            'datasheet, for example "vref": 0.8'
        )
    if vout <= vref:
        raise BlockError(f"values.vout {vout:g} V must be above the reference voltage {vref:g} V")
    if upper is None:
        upper = ohms(nearest(bottom * (vout / vref - 1)))
    real = vref * (1 + ohm_value(upper, "values.r1") / bottom)
    d.notes.append(
        f"Vout = vref x (1 + r1/r2) = {vref:g} x (1 + {upper}/{lower}) = {round(real, 3):g} V"
    )
    return str(upper), lower


def _floating_values(d: Draw, vref: float, vout: float) -> Tuple[str, str]:
    """LM317 family: the reference voltage lies across the upper resistor."""
    if vout <= vref:
        raise BlockError(f"values.vout {vout:g} V must be above the reference voltage {vref:g} V")
    upper = str(d.value("r1", "120"))
    top = ohm_value(upper, "values.r1")
    lower = str(d.value("r2", None) or ohms(nearest(top * (vout / vref - 1))))
    real = vref * (1 + ohm_value(lower, "values.r2") / top)
    d.notes.append(
        f"Vout = vref x (1 + r2/r1) = {vref:g} x (1 + {lower}/{upper}) = {round(real, 3):g} V; "
        "r1 also carries the regulator's minimum load current"
    )
    return upper, lower


def feedback_divider(d: Draw) -> None:
    given = d.nets.get("top")
    vout = volts(d.value("vout", (voltage_of(str(given)) if given else None) or 3.3), "values.vout")
    d.name("top", supply_name(vout))
    d.name("out", "FB", own=True)
    d.name("gnd", "GND")
    vref = d.values.get("vref")
    upper, lower = _feedback_values(d, volts(vref, "values.vref") if vref else None, vout)
    _divider(d, upper, lower, d.value("cff", None))
    d.heading = ("Feedback divider", 7.62)
    d.datasheet.append("vref, the range for r2, and whether cff is wanted (and its value)")


def pull_ups(d: Draw) -> None:
    lines = _strings(d.nets.get("lines") or ["SDA", "SCL"], "nets.lines")
    if len(lines) > 8 or len(set(lines)) != len(lines):
        raise BlockError("nets.lines: one to eight different net names")
    d.name("supply", "+3V3")
    value = d.value("r", "4.7k")
    x0 = 12.7
    right = x0 + 10.16 * (len(lines) - 1) + 7.62
    for i, net in enumerate(lines):
        x, y = x0 + 10.16 * i, r2(99.06 + 5.08 * (len(lines) - 1 - i))
        key = f"line{i + 1}"
        d.names[key] = net
        r = d.res(f"r{i + 1}", value, x, 88.9)
        d.upright(r, RAIL, y)
        if i:
            d.wire((x - 10.16, RAIL), (x, RAIL))
        d.wire((x, y), (right, y))
        d.port(key, right, y, 0)
        d.join("supply", (r, "1"))
        d.join(key, (r, "2"))
    d.supply("supply", x0, RAIL, 180)
    d.heading = ("Pull-ups", 7.62)
    d.notes.append("I2C: 4.7k suits 100 kHz, 2.2k suits 400 kHz; supply = the I/O supply")


def led(d: Draw) -> None:
    name = d.name("in", "LED", own=True)
    d.name("gnd", "GND")
    r = d.values.get("r")
    if r is None and d.values.get("supply") is not None:
        v, vf = volts(d.values["supply"], "values.supply"), volts(d.value("vf", 2.0), "values.vf")
        try:
            current = float(d.value("ma", 2)) / 1000
        except (TypeError, ValueError):
            raise BlockError("values.ma is the LED current in mA, for example 2") from None
        if v <= vf or current <= 0:
            raise BlockError(f"a {vf:g} V LED cannot be driven from {v:g} V this way")
        r = ohms(nearest((v - vf) / current))
        d.notes.append(f"r = (supply - vf) / current = ({v:g} - {vf:g}) V / {current * 1000:g} mA")
    y, x0 = 104.14, 15.24
    rr = d.res("r1", r or "1k", x0 + 8.89, y, 90)
    diode = d.part(
        "d1",
        "Device:LED",
        d.value("color", "green"),
        x0 + 22.86,
        y,
        180,
        "LED_SMD:LED_0603_1608Metric",
    )
    left, right = rr.pin("1"), rr.pin("2")
    if d.sheet.style(name, True)[0] == "power":
        d.supply("in", x0, RAIL, 180)
        d.wire((x0, RAIL), (x0, y), left)
    else:
        d.wire((x0, y), left)
        d.port("in", x0, y, 180)
    d.wire(right, diode.pin("2"))
    end = diode.pin("1")
    d.wire(end, (x0 + 31.75, y), (x0 + 31.75, GND))
    d.ground(x0 + 31.75, port=True)
    d.join("in", (rr, "1"))
    d.join("anode", (rr, "2"), (diode, "2"))
    d.join("gnd", (diode, "1"))
    d.heading = ("LED", x0 + 2.54)
    d.datasheet.append("the LED's forward voltage (vf) and current")


def _chip(d: Draw, example: str) -> str:
    symbol = d.values.get("symbol")
    if not symbol:
        raise BlockError(
            f'values.symbol is missing: the chip as "Library:Symbol", for example "{example}" '
            "(search_symbols finds them)"
        )
    return str(symbol)


def _one(symbol: Symbol, pattern: str, what: str, side: str) -> SymbolPin:
    found = [p for p in symbol.named(pattern) if not p.hidden] or symbol.named(pattern)
    if not found:
        names = ", ".join(clean_name(p.name) for p in symbol.pins)
        raise BlockError(f"{symbol.lib_id} has no {what} pin; its pins are {names}")
    if found[0].side not in side:
        raise BlockError(
            f"{symbol.lib_id}: this block needs the {what} pin on the "
            f"{ {'L': 'left', 'R': 'right', 'B': 'lower'}[side[0]] } side of the symbol"
        )
    if len({(p.x, p.y) for p in found}) > 1:
        raise BlockError(f"{symbol.lib_id} has several {what} pins; this block handles one")
    return found[0]


def _grounds(d: Draw, chip: Placed, pins: List[SymbolPin]) -> None:
    spots = sorted({chip.at(p) for p in pins})
    for spot in spots:
        d.wire(spot, (spot[0], GND))
    d.wire((spots[0][0], GND), (spots[-1][0], GND))
    d.ground(spots[0][0], port=True)
    d.join("gnd", *[(chip, p.num) for p in pins])


_VIN, _VOUT = r"P?V?IN|VI|VCC|VDD", r"V?OUT|VO|VO(?:UT)?/TAB"
_EN = r"EN(?:A|ABLE)?|SHDN|SHUTDOWN|ON/OFF|CE"
_FB, _GNDS = r"V?FB|V?ADJ|FEEDBACK|VSENSE|VSNS", r"[AP]?GND.*|VSS|EP|PAD|EPAD"


def ldo(d: Draw) -> None:
    lib_id = _chip(d, "Regulator_Linear:AMS1117-3.3")
    symbol = d.sheet.symbol(lib_id)
    vin, vout = _one(symbol, _VIN, "input", "L"), _one(symbol, _VOUT, "output", "R")
    if vin.y != vout.y:
        raise BlockError(f"{lib_id}: this block needs input and output pin at one height")
    enable = next((p for p in symbol.named(_EN) if not p.hidden), None)
    adjust = next((p for p in symbol.named(_FB) if not p.hidden), None)
    gnd = symbol.named(_GNDS)
    known = {p.num for p in [vin, vout, enable, adjust, *gnd] if p}
    known |= {p.num for p in symbol.pins if (p.x, p.y) in ((vin.x, vin.y), (vout.x, vout.y))}
    spare = [
        p for p in symbol.pins if p.num not in known and p.type != "no_connect" and not p.hidden
    ]
    strange = [p for p in spare if not re.fullmatch(r"NC|BP|BYP|BYPASS|NR|PG|POK", p.name.upper())]
    if strange:
        raise BlockError(
            f"{lib_id} has pins this block does not know: "
            + ", ".join(f"{p.num} {clean_name(p.name)}" for p in strange)
        )
    if not gnd and not adjust:
        raise BlockError(f"{lib_id} has no ground pin")
    if any(p.side != "B" for p in gnd):
        raise BlockError(f"{lib_id}: this block needs the ground pin at the bottom")

    m = re.search(r"[-_](\d{1,2}(?:\.\d+)?)V?(?=$|[-_A-Z])|78[LM]?(\d\d)", symbol.lib_id)
    fixed = float(m.group(1) or m.group(2)) if m else None
    named_v = voltage_of(str(d.nets.get("out") or ""))
    target = d.values.get("vout") or named_v or (fixed if not adjust else None) or 3.3
    target = volts(target, "values.vout")
    if not fixed and not adjust:
        d.notes.append(f"check that {lib_id} is the {target:g} V version")
    if fixed and not adjust and abs(fixed - target) > 0.05 * target:
        raise BlockError(f"{lib_id} gives {fixed:g} V, not {target:g} V")
    d.name("in", "+5V")
    d.name("out", supply_name(target))
    d.name("gnd", "GND")
    if d.names["in"] == d.names["out"]:
        raise BlockError("nets.in and nets.out must be different nets")

    enable_net = d.nets.get("en")
    xc = 12.7
    left = xc + (27.94 if enable and enable_net else 12.7)
    chip = d.part("u1", lib_id, symbol.lib_id.split(":")[-1], left - vin.x, RAIL + vin.y)
    cin = d.cap("cin", d.value("cin", "1u"), xc)
    d.upright(cin, RAIL, GND)
    d.ground(xc, port=not gnd)
    d.wire((xc, RAIL), (left, RAIL))
    d.supply("in", xc, RAIL, 180)
    d.join("in", (cin, "1"), (chip, vin.num))
    d.join("gnd", (cin, "2"))
    if enable:
        if enable.side != "L":
            raise BlockError(f"{lib_id}: this block needs the enable pin on the left side")
        spot = chip.at(enable)
        if enable_net:
            d.name("en", "EN")
            d.wire((left - 5.08, spot[1]), spot)
            d.port("en", left - 5.08, spot[1], 180)
            d.join("en", (chip, enable.num))
        else:
            if "~{EN" in enable.name:
                raise BlockError(f"{lib_id} is enabled by a low level: give nets.en")
            d.wire((left - 2.54, RAIL), (left - 2.54, spot[1]), spot)
            d.join("in", (chip, enable.num))
            d.notes.append(
                f"{clean_name(enable.name)} is tied to {d.names['in']}: check its maximum voltage "
                "in the datasheet"
            )
    if gnd:
        _grounds(d, chip, gnd)
    right = chip.at(vout)[0]
    d.join("out", *[(chip, p.num) for p in symbol.pins if (p.x, p.y) == (vout.x, vout.y)])
    xo = right + 12.7
    if adjust:
        spot, node = chip.at(adjust), 99.06
        vref = d.values.get("vref")
        reference = volts(vref, "values.vref") if vref else table_vref(lib_id)
        if gnd:
            upper, lower = _feedback_values(d, reference, target)
        else:
            upper, lower = _floating_values(d, reference or 1.25, target)
        ra, rb = d.res("r1", upper, xo, 88.9), d.res("r2", lower, xo, 109.22)
        d.upright(ra, RAIL, node)
        d.upright(rb, node, GND)
        d.ground(xo)
        if adjust.side == "B":
            d.wire(spot, (spot[0], node), (xo, node))
        elif adjust.side == "R":
            d.wire(spot, (spot[0] + 2.54, spot[1]), (spot[0] + 2.54, node), (xo, node))
        else:
            raise BlockError(f"{lib_id}: this block needs the adjust pin at the bottom or right")
        d.join("out", (ra, "1"))
        d.join("fb", (chip, adjust.num), (ra, "2"), (rb, "1"))
        d.join("gnd", (rb, "2"))
        d.datasheet.append("vref and the recommended divider resistors")
        xo += 12.7
    cout = d.cap("cout", d.value("cout", "10u"), xo)
    d.upright(cout, RAIL, GND)
    d.ground(xo)
    d.wire((right, RAIL), (xo, RAIL))
    d.supply("out", xo, RAIL, 0)
    d.join("out", (cout, "1"))
    d.join("gnd", (cout, "2"))
    for pin in spare:
        d.marks.append(chip.at(pin))
        d.notes.append(f"pin {pin.num} {clean_name(pin.name)} is left open; see the datasheet")
    d.heading = (f"{d.names['out']} supply", xc - 5.08)
    d.datasheet.append("cin and cout: value and type (some regulators need a certain ESR)")


#: Converters with both switches inside. Others need a catch diode, which is not drawn here.
_SYNCHRONOUS = re.compile(
    r"TPS54[23]0[28]|TPS56[23]2\d\d|TPS56320\d|TPS565208|TPS56339|AP6[23]\d{3}|AP65111|MP1470|"
    r"LMR51430|LMR50410|DIO6970",
    re.I,
)
_EN_OPEN = re.compile(r"TPS54[23]0[28]|AP632\d\d", re.I)


def buck(d: Draw) -> None:
    lib_id = _chip(d, "Regulator_Switching:TPS54202DDC")
    symbol = d.sheet.symbol(lib_id)
    vin = _one(symbol, _VIN, "input", "L")
    enable = _one(symbol, _EN, "enable", "L")
    switch = _one(symbol, r"V?SW|LX|PH", "switch", "R")
    boot = _one(symbol, r"V?BOOT|V?BST|CB|BS|BOOST", "bootstrap", "R")
    fb = _one(symbol, _FB, "feedback", "R")
    gnd = [p for p in symbol.pins if p in symbol.named(_GNDS)]
    known = {p.num for p in (vin, enable, switch, boot, fb, *gnd)}
    strange = [p for p in symbol.pins if p.num not in known and p.type != "no_connect"]
    if strange or not gnd or any(p.side != "B" for p in gnd):
        raise BlockError(
            f"{lib_id}: this block fits six-pin converters with VIN, EN, GND, SW, BOOT and FB"
            + (
                "; it also has " + ", ".join(f"{p.num} {clean_name(p.name)}" for p in strange)
                if strange
                else ""
            )
        )
    if "synchronous" in d.values:
        if d.values["synchronous"] is not True:
            raise BlockError("a converter with an external catch diode is not supported")
    elif not _SYNCHRONOUS.search(lib_id):
        raise BlockError(
            f"it is not known whether {lib_id} has both switches inside. If its datasheet says "
            '"synchronous", pass values {"synchronous": true}; a converter that needs a catch '
            "diode is not supported"
        )
    if not fb.y < min(switch.y, boot.y):
        raise BlockError(f"{lib_id}: this block needs the feedback pin below SW and BOOT")

    fixed = bool(re.search(r"\bfixed\b", symbol.description, re.I))
    given = voltage_of(str(d.nets.get("out") or ""))
    m = re.search(r"fixed (\d+(?:\.\d+)?)V", symbol.description, re.I)
    own = float(m.group(1)) if fixed and m else None
    vout = volts(d.values.get("vout") or given or own or 3.3, "values.vout")
    if own and abs(own - vout) > 0.05 * vout:
        raise BlockError(f"{lib_id} gives {own:g} V, not {vout:g} V")
    d.name("in", "VIN")
    d.name("out", supply_name(vout))
    d.name("gnd", "GND")

    # Input side
    en_net = d.nets.get("en")
    if en_net is None:
        en_net = "open" if _EN_OPEN.search(lib_id) else "EN"
    labelled = str(en_net).lower() not in ("open", "vin", "in", d.names["in"].lower())
    x1, x2 = 12.7, 25.4
    left = x2 + (27.94 if labelled else 12.7)
    chip = d.part("u1", lib_id, lib_id.split(":")[-1], left - vin.x, RAIL + vin.y)
    for role, value, x in (
        ("cin1", d.value("cin", "10u"), x1),
        ("cin2", d.value("cin2", "100n"), x2),
    ):
        c = d.cap(role, value, x)
        d.upright(c, RAIL, GND)
        d.ground(x)
        d.join("in", (c, "1"))
        d.join("gnd", (c, "2"))
    d.wire((x1, RAIL), (x2, RAIL), (left, RAIL))
    d.supply("in", x1, RAIL, 180)
    d.join("in", (chip, vin.num))
    _grounds(d, chip, gnd)
    spot = chip.at(enable)
    if labelled:
        d.names["en"] = str(en_net)
        d.wire((left - 5.08, spot[1]), spot)
        d.port("en", left - 5.08, spot[1], 180)
        d.join("en", (chip, enable.num))
    elif str(en_net).lower() == "open":
        d.marks.append(spot)
        d.notes.append(f"{clean_name(enable.name)} is left open: it relies on an internal pull-up")
    else:
        d.wire((left - 2.54, RAIL), (left - 2.54, spot[1]), spot)
        d.join("in", (chip, enable.num))
        d.notes.append(
            f"{clean_name(enable.name)} is tied to {d.names['in']}: check its maximum voltage in "
            "the datasheet"
        )

    # Switch node with the bootstrap capacitor above or below it, then the inductor
    sw, bt, fb_at = chip.at(switch), chip.at(boot), chip.at(fb)
    x = sw[0]
    if bt[1] < sw[1]:
        y_cap, x_cap = bt[1] - 5.08, x + 8.89
        first, joint, bend = r2(x_cap - 3.81), x + 15.24, x + 2.54
    else:
        y_cap, x_cap = max(88.9, bt[1] + 5.08), x + 11.43
        first, joint, bend = r2(x_cap - 3.81), x + 17.78, x + 5.08
    cb = d.cap("cboot", d.value("cboot", "100n"), x_cap, y_cap, 90)
    d.wire(bt, (bend, bt[1]), (bend, y_cap), (first, y_cap))
    d.wire(cb.pin("2"), (joint, y_cap), (joint, sw[1]))
    coil = d.part("l1", "Device:L", d.value("l", "10u"), joint + 6.35, sw[1], 90)
    d.wire(sw, (joint, sw[1]), coil.pin("1"))
    d.join("boot", (chip, boot.num), (cb, "1"))
    d.join("sw", (chip, switch.num), (cb, "2"), (coil, "1"))

    # Output side
    y, node, xd = sw[1], 99.06, r2(coil.pin("2")[0] + 5.08)
    d.wire(coil.pin("2"), (xd, y))
    d.join("out", (coil, "2"))
    d.wire(fb_at, (x + 2.54, fb_at[1]), (x + 2.54, node), (xd, node))
    last = xd
    if fixed:
        d.wire((xd, node), (xd, y))
        d.join("out", (chip, fb.num))
    else:
        vref = d.values.get("vref")
        reference = volts(vref, "values.vref") if vref else table_vref(lib_id)
        upper, lower = _feedback_values(d, reference, vout)
        yr = max(88.9, y + 5.08)
        ra, rb = d.res("r1", upper, xd, yr), d.res("r2", lower, xd, 109.22)
        d.upright(ra, y, node)
        d.upright(rb, node, GND)
        d.ground(xd)
        d.join("out", (ra, "1"))
        d.join("fb", (chip, fb.num), (ra, "2"), (rb, "1"))
        d.join("gnd", (rb, "2"))
        if d.value("cff", None):
            last = xd + 12.7
            cf = d.cap("cff", d.values["cff"], last, yr)
            d.upright(cf, y, node)
            d.wire((xd, node), (last, node))
            d.wire((xd, y), (last, y))
            d.join("out", (cf, "1"))
            d.join("fb", (cf, "2"))
        d.datasheet.append("vref, r2 and whether cff is wanted")
    outs = _strings(d.value("cout", ["22u", "22u"]), "values.cout")
    if len(outs) > 6:
        raise BlockError("values.cout: at most 6 capacitors")
    for i, value in enumerate(outs):
        xo = last + 12.7
        c = d.cap(f"cout{i + 1}", value, xo)
        d.upright(c, y, GND)
        d.wire((last, y), (xo, y))
        d.ground(xo)
        d.join("out", (c, "1"))
        d.join("gnd", (c, "2"))
        last = xo
    style = d.sheet.style(d.names["out"], True)[0]
    if not d.sheet.driven(d.names["out"]):
        # The inductor feeds this net, which KiCad cannot know.
        if len(outs) > 1:
            d.flag("out", last - 12.7, y)
        else:
            d.flag("out", last, y)
            if style == "power":
                d.wire((last, y), (last + 10.16, y))
                last += 10.16
    d.supply("out", last, y, 0)
    d.heading = (f"{d.names['out']} buck converter", x1 - 5.08)
    d.datasheet.append("l1 (value, saturation current, footprint), cin, cout and cboot")


_USB_C = "Connector:USB_C_Receptacle_USB2.0_16P"


def usb_c_sink(d: Draw) -> None:
    d.name("vbus", "VBUS")
    d.name("gnd", "GND")
    d.name("dp", "USB_D+")
    d.name("dm", "USB_D-")
    x = 22.86
    j = d.part(
        "j1",
        _USB_C,
        "USB-C",
        x,
        RAIL + 15.24,
        footprint="Connector_USB:USB_C_Receptacle_HRO_TYPE-C-31-M-12",
    )
    right = j.pin("A4")[0]
    if j.pin("A4") != (right, RAIL) or j.pin("A1") != (x, GND):
        raise BlockError(f"{_USB_C} is drawn differently in this KiCad version")
    # Supply and ground
    d.wire((right, RAIL), (right + 7.62, RAIL))
    d.join("vbus", (j, "VBUS"))
    if d.flag("vbus", right + 20.32, RAIL):
        d.wire((right + 7.62, RAIL), (right + 20.32, RAIL))
        if d.sheet.style(d.names["vbus"], True)[0] == "power":
            d.supply("vbus", right + 7.62, RAIL, 0)
        else:
            d.supply("vbus", right + 20.32, RAIL, 0)
    else:
        d.supply("vbus", right + 7.62, RAIL, 0)
    shield = j.pin("SH")
    d.wire(shield, (x, GND))
    d.ground(x, port=True)
    d.join("gnd", (j, "GND"), (j, "SH"))
    if d.flag("gnd", shield[0] - 7.62, GND, 180):
        d.wire((shield[0] - 7.62, GND), shield)
    # Data: both pins of each line joined at the connector
    dm1, dm2, dp1, dp2 = (j.pin(n) for n in ("A7", "B7", "A6", "B6"))
    d.wire(dm1, (right + 2.54, dm1[1]), (right + 2.54, dm2[1]))
    d.wire(dp2, (right + 2.54, dp2[1]), (right + 2.54, dp1[1]))
    d.join("dm", (j, "A7"), (j, "B7"))
    d.join("dp", (j, "A6"), (j, "B6"))
    esd = d.value("esd", True)
    longest = max(len(d.names["dp"]), len(d.names["dm"]))
    if esd is True or str(esd).lower() in ("true", "yes"):
        # The lines enter on the left and leave on the right; the same name on both sides
        # joins them, as the chip does inside.
        text = math.ceil((longest * 1.3 + 2.54) / 2.54) * 2.54
        ex, ey = r2(right + 15.24 + text), 106.68
        d.tag("dm", right + 10.16, ey)
        d.tag("dp", right + 10.16, ey + 2.54)
        u = d.part("u1", "Power_Protection:USBLC6-2SC6", "USBLC6-2SC6", ex, ey)
        d.wire(dm2, (right + 7.62, dm2[1]), (right + 7.62, ey), u.pin("1"))
        d.wire(dp1, (right + 5.08, dp1[1]), (right + 5.08, ey + 2.54), u.pin("3"))
        out = ex + 10.16
        d.wire(u.pin("6"), (out, ey))
        d.wire(u.pin("4"), (out, ey + 2.54))
        d.port("dm", out, ey, 0)
        d.port("dp", out, ey + 2.54, 0)
        top, low = u.pin("5"), u.pin("2")
        d.supply("vbus", top[0], top[1], 90, port=False)
        d.wire(low, (low[0], GND))
        d.ground(low[0])
        d.join("dm", (u, "1"), (u, "6"))
        d.join("dp", (u, "3"), (u, "4"))
        d.join("vbus", (u, "5"))
        d.join("gnd", (u, "2"))
    else:
        out = right + 10.16
        d.wire(dm2, (out, dm2[1]))
        d.wire(dp1, (out, dp1[1]))
        d.port("dm", out, dm2[1], 0)
        d.port("dp", out, dp1[1], 0)
        d.notes.append("no ESD protection on the data lines (values.esd is false)")
    # CC resistors to the right of everything, so that their lines cross nothing
    near = r2(out + math.ceil((longest * 1.3 + 7.62) / 2.54) * 2.54)
    for role, pin, column in (("r2", "B5", near), ("r1", "A5", r2(near + 12.7))):
        key = f"cc{role[1]}"
        r = d.res(role, "5.1k", column, 99.06)
        at = j.pin(pin)
        d.wire(at, (column, at[1]), r.pin("1"))
        d.wire(r.pin("2"), (column, GND))
        d.ground(column)
        d.join(key, (j, pin), (r, "1"))
        d.join("gnd", (r, "2"))
    d.marks += [j.pin("A8"), j.pin("B8")]
    d.heading = ("USB-C input", 7.62)
    d.notes.append("5.1k on each CC pin is fixed by the USB-C standard for a sink")
    d.datasheet.append("the connector's footprint: check it against the part you buy")


def _button(d: Draw, key: str, x: float) -> None:
    """A push button from the line at y 99.06 down to ground."""
    s = d.part(
        "sw1", "Switch:SW_Push", "Button", x, 109.22, 270, "Button_Switch_SMD:SW_SPST_B3U-1000P"
    )
    d.upright(s, 99.06, GND)
    d.ground(x)
    d.join(key, (s, "1"))
    d.join("gnd", (s, "2"))


def reset_rc(d: Draw) -> None:
    d.name("supply", "+3V3")
    d.name("reset", "RESET", own=True)
    d.name("gnd", "GND")
    x = 12.7
    r = d.res("r1", d.value("r", "10k"), x, 88.9)
    c = d.cap("c1", d.value("c", "100n"), x, 109.22)
    d.upright(r, RAIL, 99.06)
    d.upright(c, 99.06, GND)
    d.supply("supply", x, RAIL, 0)
    d.ground(x, port=True)
    d.join("supply", (r, "1"))
    d.join("reset", (r, "2"), (c, "1"))
    d.join("gnd", (c, "2"))
    end = x + 7.62
    if d.value("button", False) in (True, "true", "yes"):
        _button(d, "reset", x + 15.24)
        end = x + 22.86
    d.wire((x, 99.06), (end, 99.06))
    d.port("reset", end, 99.06, 0)
    d.heading = ("Reset", 7.62)
    d.notes.append("delay = r x c, about 1 ms with 10k and 100n; ESP32 modules want 1u")
    d.datasheet.append("the reset pin's pull-up and capacitor")


def button(d: Draw) -> None:
    d.name("signal", "BUTTON", own=True)
    d.name("gnd", "GND")
    x = 12.7
    _button(d, "signal", x)
    d.ports.append(Port("gnd", d.names["gnd"], (x, GND)))
    d.wire((x, 99.06), (x + 7.62, 99.06))
    d.port("signal", x + 7.62, 99.06, 0)
    d.heading = ("Button", 7.62)
    d.notes.append("the line needs a pull-up: inside the chip, or a resistor (block reset_rc)")


def crystal(d: Draw) -> None:
    d.name("xin", "XIN", own=True)
    d.name("xout", "XOUT", own=True)
    d.name("gnd", "GND")
    value = d.values.get("c")
    if value is None:
        try:
            load, stray = float(d.value("cl", 12)), float(d.value("cstray", 4))
        except (TypeError, ValueError):
            raise BlockError("values.cl and values.cstray are numbers in pF") from None
        if load <= stray:
            raise BlockError("values.cl must be larger than values.cstray")
        value = f"{nearest(2 * (load - stray), _E12):g}p"
        d.notes.append(f"c = 2 x (cl - cstray) = 2 x ({load:g} - {stray:g}) pF, next: {value}")
    x = 22.86
    upper, lower = 99.06, 106.68
    y = d.part(
        "y1",
        "Device:Crystal",
        d.value("frequency", "16 MHz"),
        x,
        102.87,
        90,
        "Crystal:Crystal_SMD_5032-2Pin_5.0x3.2mm",
    )
    c1 = d.cap("c1", value, x + 13.97, upper, 90)
    c2 = d.cap("c2", value, x + 13.97, lower, 90)
    side = x + 22.86
    for key, line, pin, c in (("xin", upper, "2", c1), ("xout", lower, "1", c2)):
        d.wire((x - 7.62, line), (x, line), c.pin("1"))
        d.port(key, x - 7.62, line, 180)
        d.wire(c.pin("2"), (side, line))
        d.join(key, (y, pin), (c, "1"))
        d.join("gnd", (c, "2"))
    d.wire((side, upper), (side, lower), (side, GND))
    d.ground(side, port=True)
    d.heading = ("Crystal", x - 7.62)
    d.datasheet.append("cl, the load capacitance in the crystal's datasheet")


def low_side_switch(d: Draw) -> None:
    lib_id = str(d.value("symbol", "Transistor_FET:AO3400A"))
    symbol = d.sheet.symbol(lib_id)
    if re.search(r"P-?channel|PMOS", f"{symbol.description} {lib_id}", re.I):
        raise BlockError(f"{lib_id} is a P-channel type; this block needs an N-channel MOSFET")
    gate = _one(symbol, r"G", "gate", "L")
    drain = [p for p in symbol.named(r"D") if p.side == "T"]
    source = [p for p in symbol.named(r"S") if p.side == "B"]
    if not drain or not source or len(symbol.pins) != 3:
        raise BlockError(f"{lib_id}: this block needs a three-pin MOSFET symbol with D on top")
    d.name("gate", "SWITCH_ON", own=True)
    d.name("load", "LOAD-", own=True)
    d.name("gnd", "GND")
    want = d.value("diode", bool(d.nets.get("supply")))
    diode = want in (True, "true", "yes")
    line, x = 104.14, 20.32
    rg = d.res("rg", d.value("rg", "100"), x + 6.35, line, 90)
    xp = r2(rg.pin("2")[0] + 6.35)
    rp = d.res("rgs", d.value("rgs", "100k"), xp, 111.76)
    q = d.part("q1", lib_id, lib_id.split(":")[-1], xp + 7.62 - gate.x, line + gate.y)
    d.wire((x, line), rg.pin("1"))
    d.port("gate", x, line, 180)
    d.wire(rg.pin("2"), (xp, line), q.at(gate))
    d.upright(rp, line, GND)
    d.ground(xp)
    low, high = q.at(source[0]), q.at(drain[0])
    d.wire(low, (low[0], GND))
    d.ground(low[0], port=True)
    d.join("gate", (rg, "1"))
    d.join("gate_pin", (rg, "2"), (rp, "1"), (q, gate.num))
    d.join("gnd", (rp, "2"), (q, source[0].num))
    d.join("load", (q, drain[0].num))
    level = 95.25
    end = high[0] + 10.16
    if diode:
        d.name("supply", "+5V")
        xd = high[0] + 12.7
        k = d.part(
            "d1",
            "Device:D_Schottky",
            d.value("diode_type", "B5819W"),
            xd,
            88.9,
            270,
            "Diode_SMD:D_SOD-123",
        )
        d.upright(k, RAIL, level)
        d.supply("supply", xd, RAIL, 0)
        d.join("supply", (k, "1"))
        d.join("load", (k, "2"))
        end = xd + 7.62
    d.wire(high, (high[0], level), (end, level))
    d.port("load", end, level, 0)
    d.heading = ("Low-side switch", x)
    if not diode:
        d.notes.append(
            'no flyback diode: for a relay, motor or valve give nets.supply, or "diode": true'
        )
    d.notes.append(f"the load goes between its supply and {d.names['load']}")
    d.datasheet.append("the MOSFET: gate threshold below the drive voltage, current, voltage")


def pin_header(d: Draw) -> None:
    pins = d.nets.get("pins") or ["+3V3", "GND", "SDA", "SCL"]
    if isinstance(pins, str):
        pins = [p.strip() for p in pins.split(",")]
    if not 1 <= len(pins) <= 40:
        raise BlockError("nets.pins: 1 to 40 net names, pin 1 first; use NC for an unused pin")
    n = len(pins)
    x = 15.24
    j = d.part(
        "j1",
        f"Connector_Generic:Conn_01x{n:02}",
        d.value("title", f"Header 1x{n:02}"),
        x,
        RAIL,
        footprint=f"Connector_PinHeader_2.54mm:PinHeader_1x{n:02}_P2.54mm_Vertical",
        mirror=True,
    )
    keys: Dict[str, str] = {}
    for i, net in enumerate(pins, 1):
        at = j.pin(str(i))
        net = str(net).strip()
        if net.upper() in ("", "NC"):
            d.marks.append(at)
            continue
        key = keys.setdefault(net, f"pin{i}")
        d.names[key] = net
        d.wire(at, (at[0] + 5.08, at[1]))
        style, _ = d.sheet.style(net, True)
        if style == "power":  # a global label of the same name is the same net
            style = "global_label"
        d.labels.append(LabelMark(style, net, r2(at[0] + 5.08), at[1], 0))
        d.ports.append(Port(f"pin{i}", net, (r2(at[0] + 5.08), at[1])))
        d.join(key, (j, str(i)))
    d.heading = (str(d.value("title", "Connector")), 7.62)
    d.notes.append(
        "if this connector feeds a supply net, add one PWR_FLAG on that net and one on ground"
    )


# --------------------------------------------------------------------------- #
# The list
# --------------------------------------------------------------------------- #


@dataclass
class Block:
    draw: Callable[[Draw], None]
    purpose: str
    nets: Dict[str, str]
    values: Dict[str, str]
    #: Values the size in list_blocks is worked out with.
    example: Dict[str, Any] = field(default_factory=dict)


_G = "ground (GND)"
BLOCKS: Dict[str, Block] = {
    "decoupling": Block(
        decoupling,
        "capacitors from one supply to ground",
        {"supply": "supply (+3V3)", "gnd": _G},
        {"caps": 'list, one part each (["100n", "10u"])'},
    ),
    "divider": Block(
        divider,
        "two resistors that scale a voltage down",
        {"top": "voltage to divide (+5V)", "out": "divided voltage (VSENSE)", "gnd": _G},
        {"r1": "upper (100k)", "r2": "lower (47k); Vout = Vtop x r2/(r1+r2)"},
    ),
    "feedback_divider": Block(
        feedback_divider,
        "sets a regulator's output voltage",
        {"top": "regulator output (from vout)", "out": "to the FB or ADJ pin (FB)", "gnd": _G},
        {
            "vout": "output voltage (from the net name, else 3.3)",
            "vref": "reference voltage from the datasheet, required",
            "r2": "lower (22.1k)",
            "r1": "upper (r2 x (vout/vref - 1), next E96 value)",
            "cff": "feed-forward capacitor across r1 (none)",
        },
        {"vref": 0.8},
    ),
    "pull_ups": Block(
        pull_ups,
        "one pull-up resistor per line, for example I2C",
        {"lines": 'list of nets (["SDA", "SCL"])', "supply": "I/O supply (+3V3)"},
        {"r": "each resistor (4.7k)"},
    ),
    "led": Block(
        led,
        "LED with series resistor to ground, driven by a pin or a supply",
        {"in": "signal, or a supply for a power light (LED)", "gnd": _G},
        {
            "r": "resistor (1k)",
            "supply": "volts, to compute r = (supply - vf) / ma",
            "vf": "forward voltage (2.0)",
            "ma": "current in mA (2)",
            "color": "text of the LED (green)",
        },
    ),
    "ldo": Block(
        ldo,
        "linear regulator with capacitors, three- or five-pin symbol, fixed or adjustable",
        {
            "in": "input (+5V)",
            "out": "output (from the part's voltage)",
            "en": "enable signal (tied to the input)",
            "gnd": _G,
        },
        {
            "symbol": 'required, for example "Regulator_Linear:AMS1117-3.3"',
            "cin": "(1u)",
            "cout": "(10u)",
            "vout": "for adjustable parts (from nets.out, else 3.3)",
            "vref": "for adjustable parts (known for common ones)",
            "r1": "upper divider resistor (computed; 120 for the LM317 family)",
            "r2": "lower divider resistor (22.1k; computed for the LM317 family)",
        },
        {"symbol": "Regulator_Linear:AMS1117-3.3"},
    ),
    "buck": Block(
        buck,
        "synchronous step-down converter around a six-pin chip (VIN, EN, GND, SW, BOOT, FB)",
        {
            "in": "input (VIN)",
            "out": "output (from vout)",
            "en": 'a signal, "VIN" to tie it, or "open" (open where a pull-up is inside, else EN)',
            "gnd": _G,
        },
        {
            "symbol": 'required, for example "Regulator_Switching:TPS54202DDC"',
            "vout": "output voltage (from nets.out, else 3.3)",
            "vref": "feedback voltage (known for common parts)",
            "r2": "lower divider resistor (22.1k)",
            "r1": "upper (r2 x (vout/vref - 1), next E96 value)",
            "cff": "feed-forward capacitor (none)",
            "l": "inductor (10u)",
            "cin": "(10u)",
            "cin2": "(100n)",
            "cout": 'list (["22u", "22u"])',
            "cboot": "(100n)",
            "synchronous": "true, for a chip the block does not know",
        },
        {"symbol": "Regulator_Switching:TPS54202DDC"},
    ),
    "usb_c_sink": Block(
        usb_c_sink,
        "USB-C 2.0 receptacle (16 pins) that takes power, with CC resistors and ESD part",
        {"vbus": "5 V out (VBUS)", "dp": "(USB_D+)", "dm": "(USB_D-)", "gnd": _G},
        {"esd": "USBLC6-2SC6 on the data lines (true)"},
    ),
    "reset_rc": Block(
        reset_rc,
        "reset or enable line: pull-up, capacitor, optional button",
        {"supply": "(+3V3)", "reset": "to the reset pin (RESET)", "gnd": _G},
        {"r": "(10k)", "c": "(100n; 1u for ESP32)", "button": "true adds a push button (false)"},
    ),
    "button": Block(
        button,
        "push button from a line to ground (boot, user)",
        {"signal": "line to the chip (BUTTON)", "gnd": _G},
        {},
    ),
    "crystal": Block(
        crystal,
        "crystal with two load capacitors",
        {"xin": "(XIN)", "xout": "(XOUT)", "gnd": _G},
        {
            "frequency": "text (16 MHz)",
            "cl": "load capacitance in pF (12)",
            "cstray": "stray capacitance in pF (4)",
            "c": "each capacitor (2 x (cl - cstray), next E12 value)",
        },
    ),
    "low_side_switch": Block(
        low_side_switch,
        "N-channel MOSFET that switches a load to ground, optional flyback diode",
        {
            "gate": "control signal (SWITCH_ON)",
            "load": "lower end of the load (LOAD-)",
            "supply": "the load's supply; giving it adds the diode",
            "gnd": _G,
        },
        {
            "symbol": "three-pin MOSFET (Transistor_FET:AO3400A)",
            "rg": "gate resistor (100)",
            "rgs": "pull-down (100k)",
            "diode": "true or false",
            "diode_type": "(B5819W)",
        },
    ),
    "pin_header": Block(
        pin_header,
        "one-row pin header with a named net on each pin",
        {"pins": 'list, pin 1 first, NC = unused (["+3V3", "GND", "SDA", "SCL"])'},
        {"title": "heading and value"},
    ),
}
