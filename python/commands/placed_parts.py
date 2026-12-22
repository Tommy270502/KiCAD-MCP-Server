"""The parts on a sheet with their pins: number, name, position and side.

One reading of the file serves every tool that tells the caller where pins are.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from commands.pin_locator import PinLocator
from commands.schematic_analysis import (
    _compute_pin_outward_directions,
    _load_sexp,
    _no_connect_points,
    _parse_symbols,
    _to_iu,
)
from sexpdata import Symbol
from utils.project_netlist import ProjectNets, project_root, sheet_references
from utils.sheet_tree import sheet_tree

# The drawing order of the sides in a reply.
SIDES = ("left", "right", "top", "bottom")
NO_NET_DATA = "?"


@dataclass
class PlacedPin:
    number: str
    name: str
    type: str
    x: float
    y: float
    #: Where the pin leaves the body, as drawn: a wire continues in this direction.
    side: str
    no_connect: bool = False
    #: Its net; None when it is open. Unset (NO_NET_DATA) when no netlist was read.
    net: Optional[str] = NO_NET_DATA

    @property
    def angle(self) -> int:
        return {"right": 0, "top": 90, "left": 180, "bottom": 270}[self.side]

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "number": self.number,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "side": self.side,
        }
        if self.net != NO_NET_DATA:
            out["net"] = self.net
        if self.no_connect:
            out["noConnect"] = True
        return out

    @property
    def point(self) -> Tuple[int, int]:
        return _to_iu(self.x, self.y)


@dataclass
class PlacedPart:
    reference: str
    symbol: str
    unit: int
    x: float
    y: float
    rotation: float
    mirror: str
    pins: List[PlacedPin] = field(default_factory=list)
    #: Units the symbol has; 1 for an ordinary part.
    units: int = 1

    @property
    def is_power(self) -> bool:
        return self.reference.startswith("#")

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "reference": self.reference,
            "symbol": self.symbol,
            "position": {"x": self.x, "y": self.y},
            "rotation": self.rotation,
            "pins": [p.as_dict() for p in self.pins],
        }
        if self.mirror:
            out["mirror"] = self.mirror
        if self.units > 1:
            out["unit"], out["units"] = self.unit, self.units
        return out


def _number(value: float) -> float:
    """Rounded to KiCad's resolution, whole numbers without a fraction (#521)."""
    rounded = round(value, 4)
    return int(rounded) if rounded == int(rounded) else rounded


def _side(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "right" if dx > 0 else "left"
    return "bottom" if dy > 0 else "top"


def _definitions(sexp: list) -> Dict[str, Dict[str, Dict]]:
    section = next(
        (i for i in sexp if isinstance(i, list) and i[:1] == [Symbol("lib_symbols")]), []
    )
    return {
        str(item[1]): PinLocator.parse_symbol_definition(item)
        for item in section[1:]
        if isinstance(item, list) and len(item) > 1 and item[0] == Symbol("symbol")
    }


def _lib_names(sexp: list) -> List[Optional[str]]:
    """The (lib_name ...) of each placed symbol: a changed copy KiCad keeps in the sheet."""
    names: List[Optional[str]] = []
    for item in sexp:
        if isinstance(item, list) and len(item) >= 2 and item[0] == Symbol("symbol"):
            sub = next(
                (s for s in item if isinstance(s, list) and s[:1] == [Symbol("lib_name")]), None
            )
            names.append(str(sub[1]) if sub else None)
    return names


def read_parts(schematic: Any, references: Optional[Iterable[str]] = None) -> List[PlacedPart]:
    """The placed parts of a sheet in file order, one entry per placed unit.

    *schematic* is a path or an already parsed sheet. Each unit has its own pins
    only, at the place where that unit stands.
    """
    sexp = schematic if isinstance(schematic, list) else _load_sexp(Path(schematic))
    wanted = None if references is None else set(references)
    definitions = _definitions(sexp)
    no_connects: Set[Tuple[int, int]] = _no_connect_points(sexp)
    parts: List[PlacedPart] = []
    for symbol, lib_name in zip(_parse_symbols(sexp), _lib_names(sexp)):
        reference = symbol["reference"].rstrip("_")
        if not reference or reference.startswith("_TEMPLATE"):
            continue
        if wanted is not None and reference not in wanted:
            continue
        lib_id = symbol["lib_id"]
        bare = lib_id.split(":")[-1]
        pins = next(
            (definitions[n] for n in (lib_name, lib_id, bare) if n and n in definitions), None
        )
        if pins is None:
            # Older sheets: "BAT_18650_3" for lib_id "custom:BAT_18650".
            pins = next(
                (
                    d
                    for n, d in definitions.items()
                    if n.split(":")[-1].startswith(bare + "_") and n[-1].isdigit()
                ),
                {},
            )
        own = {n: p for n, p in pins.items() if p.get("unit", 0) in (0, symbol["unit"])}
        part = PlacedPart(
            reference=reference,
            symbol=lib_id,
            unit=symbol["unit"],
            x=_number(symbol["x"]),
            y=_number(symbol["y"]),
            rotation=_number(symbol["rotation"]),
            mirror="x" if symbol["mirror_x"] else ("y" if symbol["mirror_y"] else ""),
            units=max([p.get("unit", 0) for p in pins.values()] + [1]),
        )
        for (number, data), (x, y, dx, dy) in zip(
            own.items(), _compute_pin_outward_directions(symbol, own)
        ):
            name = str(data.get("name") or "")
            part.pins.append(
                PlacedPin(
                    number=str(number),
                    name="" if name == "~" else name,
                    type=str(data.get("type", "")),
                    x=_number(x),
                    y=_number(y),
                    side=_side(dx, dy),
                    no_connect=_to_iu(x, y) in no_connects,
                )
            )
        parts.append(part)
    return parts


def add_nets(parts: Iterable[PlacedPart], nets: ProjectNets) -> None:
    """Writes onto each pin the net KiCad has it on, or None when it is open."""
    if nets.netlist is None:
        return
    for part in parts:
        for pin in part.pins:
            if (part.reference, pin.number) in nets.pin_nets:
                pin.net = nets.net_of(part.reference, pin.number)


def wanted_references(params: Dict[str, Any]) -> List[str]:
    """``reference`` and/or ``references`` of a tool call, each once, in order."""
    many = params.get("references") or []
    if isinstance(many, str):
        many = many.split(",")
    single = params.get("reference")
    asked = ([single] if single else []) + list(many)
    return list(dict.fromkeys(str(r).strip() for r in asked if str(r).strip()))


def missing_reference_message(missing: List[str], sheet: Path) -> str:
    """Where the missing parts are, or which parts there are: the next call can be right."""
    root = project_root(sheet)
    here = os.path.realpath(sheet)
    others = [s for s in sheet_tree(root) if os.path.realpath(s) != here]
    lines, unknown = [], []
    for reference in missing:
        found = [s for s in others if reference in sheet_references(s)]
        if found:
            lines.append(f"{reference} is not on {sheet.name} but on {found[0]}")
        else:
            unknown.append(reference)
    if unknown:
        known = sorted({p.reference for p in read_parts(sheet)}, key=natural_key)
        lines.append(
            f"{', '.join(unknown)} not found. Parts on {sheet.name}: {', '.join(known) or 'none'}"
        )
    return "; ".join(lines)


def natural_key(text: str) -> List[Any]:
    """Sort R2 before R10."""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.split(r"(\d+)", text) if t]
