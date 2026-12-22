"""Choose and check JLCPCB parts for a whole schematic in one call.

``source_schematic_parts`` reads every part of a project from KiCad's own
netlist, puts equal ones on one line, works out what each line needs (value,
package of the assigned footprint, rating against the rail it sits on) and
picks the best catalogue part. ``audit_bom`` runs the same checks on the numbers
a design already has. Replies are plain text, one line per BOM line.
"""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from commands import part_values as pv
from commands.jlcpcb_package import LCSC_FIELDS, _natural
from commands.part_search import (
    EXTENDED_FEE_USD,
    TIERS,
    PartSearch,
    _ordered,
    fee,
    misses,
    money,
    part_line,
    price_at,
    price_breaks,
    rank,
    shortfall,
    spec_of,
    stock_of,
    tier,
)
from commands.part_values import Spec
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.kicad_cli import resolve_kicad_cli
from utils.kicad_netlist import Netlist, export_netlist
from utils.sexpr_format import QUOTED_VALUE, match_paren, unescape_sexpr_string
from utils.sheet_tree import instance_paths, sheet_tree

logger = logging.getLogger("kicad_interface")

NO_CATALOGUE = (
    "the local JLCPCB catalogue is missing or empty; run download_jlcpcb_database once, then retry"
)
WRITTEN_FIELDS = ("LCSC", "MPN", "Manufacturer", "JLCPCB_Library")
MPN_FIELDS = ("MPN", "Manufacturer Part Number", "Mfr. Part #", "Mfr Part", "PartNumber")

#: A capacitor's rating over the voltage of its net.
VOLTAGE_MARGIN = 1.5


def _fail(message: str) -> Dict[str, Any]:
    return {"success": False, "message": message}


def _engine(manager: Any) -> Optional[PartSearch]:
    conn = getattr(manager, "conn", None)
    if conn is None or conn.execute("SELECT 1 FROM components LIMIT 1").fetchone() is None:
        return None
    return PartSearch(manager)


# --------------------------------------------------------------------------- #
# Searching, one part, alternatives
# --------------------------------------------------------------------------- #


def search_parts(manager: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    engine = _engine(manager)
    if engine is None:
        return _fail(NO_CATALOGUE)
    try:
        in_stock = params.get("in_stock")
        return engine.search(
            query=params.get("query"),
            category=params.get("category"),
            package=params.get("package"),
            library_type=params.get("library_type"),
            manufacturer=params.get("manufacturer"),
            in_stock=True if in_stock is None else bool(in_stock),
            limit=int(params.get("limit") or 8),
            quantity=int(params.get("quantity") or 1),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Error searching JLCPCB parts: {exc}", exc_info=True)
        return _fail(f"Search failed: {exc}")


def alternatives(manager: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    code = str(params.get("lcsc_number") or "").strip().upper()
    if not code:
        return _fail('Missing lcsc_number parameter, e.g. {"lcsc_number": "C25744"}')
    engine = _engine(manager)
    if engine is None:
        return _fail(NO_CATALOGUE)
    try:
        return engine.alternatives(
            code, int(params.get("limit") or 5), int(params.get("quantity") or 1)
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Error suggesting alternatives: {exc}", exc_info=True)
        return _fail(f"Failed to suggest alternatives: {exc}")


def part_numbers(params: Dict[str, Any]) -> List[str]:
    """The C-numbers asked for: one, a list, or several in one text; no repeats."""
    raw = params.get("lcsc_number") or params.get("lcsc_numbers") or []
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    found: List[str] = []
    for item in items:
        for code in re.split(r"[\s,;]+", str(item).strip()):
            code = code.upper()
            code = f"C{code}" if code.isdigit() else code
            if code and code not in found:
                found.append(code)
    return found


def parts_reply(
    manager: Any, found: Sequence[Tuple[str, Optional[Dict[str, Any]], str]], params: Dict[str, Any]
) -> Dict[str, Any]:
    """The answer of get_jlcpcb_part for the parts that were looked up."""
    quantity = int(params.get("quantity") or 1)
    lines, parts = [], []
    for code, part, source in found:
        if not part:
            lines.append(
                f"{code}: not found in the local catalogue (mistyped, or not in stock when the "
                "catalogue was made)"
            )
            continue
        part.setdefault("lcsc", code)
        kind = spec_of(part).kind
        footprints = manager.map_package_to_footprint(part.get("package") or "", kind)
        parts.append({"part": part, "source": source, "footprints": footprints})
        lines.append(part_line(part, quantity))
        detail = [
            (
                f"footprint {' or '.join(footprints)}"
                if footprints
                else f"no standard KiCad footprint known for {part.get('package') or 'its package'}: "
                "compare with the datasheet"
            )
        ]
        if fee(part):
            detail.append(f"loading fee {EXTENDED_FEE_USD:g} USD per order")
        if source == "live-api":
            detail.append("live data")
        if len(found) == 1:
            breaks = price_breaks(part)
            if len(breaks) > 1:
                detail.append("prices " + ", ".join(f"{q}+: {money(p)}" for q, p in breaks))
            if part.get("datasheet"):
                detail.append(str(part["datasheet"]))
        lines.append("  " + " | ".join(detail))
    if not parts:
        return _fail("Part not found. " + "\n".join(lines))
    return {
        "success": True,
        "part": parts[0]["part"],
        "source": parts[0]["source"],
        "footprints": parts[0]["footprints"],
        "parts": parts,
        "missing": [code for code, part, _ in found if not part],
        "text": "\n".join(lines),
    }


# --------------------------------------------------------------------------- #
# Reading a design
# --------------------------------------------------------------------------- #


class DesignError(ValueError):
    """The design cannot be read; the message is meant for the caller."""


@dataclass
class Item:
    """One part of the design."""

    reference: str
    value: str
    footprint: str
    number: str = ""  # LCSC
    mpn: str = ""
    symbol: str = ""
    uuid: str = ""
    fields: Dict[str, str] = field(default_factory=dict)
    rails: List[Tuple[str, Optional[float], str]] = field(default_factory=list)


@dataclass
class Line:
    """Parts that are bought as one: same value, same footprint."""

    items: List[Item]
    want: Spec
    part: Optional[Dict[str, Any]] = None
    was: str = ""  # the number the drawing has now
    others: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    decide: str = ""  # why the tool cannot decide
    new_value: str = ""
    high_current: float = 0.0
    volts: Optional[float] = None  # the highest known voltage across a capacitor
    unknown_volts: bool = False

    @property
    def refs(self) -> List[str]:
        return [i.reference for i in self.items]

    @property
    def name(self) -> str:
        return " ".join(self.refs)


_NOT_BOUGHT = re.compile(
    r"^(TestPoint|Fiducial|MountingHole|NetTie|Symbol|Logo\w*)\w*:|SolderJumper|Fiducial|MountingHole_\d"
)


def read_design(schematic: str) -> Tuple[Path, List[Item], Dict[str, List[str]]]:
    """Root sheet, the parts to buy, and what was left out ({reason: references})."""
    path = Path(str(schematic or ""))
    if not str(schematic or "").endswith(".kicad_sch") or not path.is_file():
        raise DesignError(
            f"schematicPath must name an existing .kicad_sch file, got {schematic!r}; "
            'example: {"schematicPath": "/home/me/demo/demo.kicad_sch"}'
        )
    root = instance_paths(path)[0] or path
    cli = resolve_kicad_cli()
    if not cli:
        raise DesignError("not verified: kicad-cli was not found (set KICAD_CLI)")
    netlist = export_netlist(cli, str(root))
    if netlist is None:
        raise DesignError(f"not verified: KiCad could not make a netlist of {root}; run ERC first")
    items, left_out = design_items(netlist)
    return root, items, left_out


def design_items(netlist: Netlist) -> Tuple[List[Item], Dict[str, List[str]]]:
    usb = {net for pin, net in netlist.pad_nets.items() if _is_vbus(netlist.pin_names.get(pin, ""))}
    pins: Dict[str, List[str]] = {}
    for (reference, _pin), net in netlist.pad_nets.items():
        pins.setdefault(reference, []).append(net)
    items: List[Item] = []
    left_out: Dict[str, List[str]] = {}
    for comp in sorted(netlist.components, key=lambda c: _natural(c["reference"])):
        reference = comp["reference"]
        reason = ""
        if reference.startswith("#"):
            continue
        if comp.get("dnp") or comp["value"].strip().upper() in ("DNP", "DNI", "DNF"):
            reason = "do not populate"
        elif comp.get("exclude_from_bom"):
            reason = "excluded from the BOM"
        elif _NOT_BOUGHT.search(comp["footprint"]):
            reason = "nothing to buy"
        if reason:
            left_out.setdefault(reason, []).append(reference)
            continue
        fields = comp.get("fields") or {}
        rails = []
        for net in dict.fromkeys(pins.get(reference, [])):
            volts, why = pv.net_voltage(net)
            if volts is None and net in usb:
                volts, why = 5.0, "USB, from the connector's VBUS pin"
            rails.append((net, volts, why))
        items.append(
            Item(
                reference=reference,
                value=comp["value"].strip(),
                footprint=comp["footprint"],
                number=_first(fields, LCSC_FIELDS).upper(),
                mpn=_first(fields, MPN_FIELDS),
                symbol=comp.get("symbol", ""),
                uuid=comp.get("uuid", ""),
                fields=fields,
                rails=rails,
            )
        )
    return items, left_out


def _is_vbus(pin: str) -> bool:
    return bool(re.match(r"^(USB_?)?VBUS(_?[A-Z]?\d+)?$", pin.strip().upper()))


def _first(fields: Dict[str, str], names: Iterable[str]) -> str:
    low = {k.lower(): v for k, v in fields.items()}
    for name in names:
        value = str(low.get(name.lower()) or "").strip()
        if value and value not in ("~", "-"):
            return value
    return ""


def kind_of(item: Item) -> str:
    """R C L FB Y LED or "" from the symbol, the footprint and the reference."""
    letters = re.match(r"^[A-Za-z]*", item.reference)
    prefix = letters[0].upper() if letters else ""
    symbol = item.symbol.split(":")[-1].upper()
    name = item.footprint.split(":")[-1].upper()
    if "FERRITE" in symbol or prefix == "FB":
        return "FB"
    if symbol == "LED" or symbol.startswith("LED_") or prefix == "LED" or name.startswith("LED_"):
        return "LED"
    if "CRYSTAL" in symbol or prefix == "Y" or name.startswith("CRYSTAL_"):
        return "Y"
    if prefix in ("R", "RN", "C", "L"):
        return prefix[0]
    return ""


def need_of(item: Item, constraint: str = "") -> Line:
    """What this part must be, from its value, its fields, a constraint and its nets."""
    kind = kind_of(item)
    want = pv.read_text(item.value, kind)
    line = Line([item], want)
    if want.kind != kind and kind != "":
        want.kind = want.kind if want.kind in ("L", "FB", "R", "C", "Y") else kind
    want.package = pv.package_of(item.footprint)
    asked = pv.read_text(constraint, want.kind) if constraint else Spec()
    fields = {re.sub(r"[^a-z]", "", k.lower()): str(v) for k, v in item.fields.items()}

    def rating(*names: str) -> Spec:
        for name in names:
            if fields.get(name):
                return pv.read_text(fields[name], want.kind)
        return Spec()

    if want.kind == "C":
        want.voltage = _most(want.voltage, rating("voltage", "voltagerating", "vrated").voltage)
        want.dielectric = want.dielectric or rating("dielectric", "tempcoef").dielectric
        want.style = _capacitor_style(item, want)
        _cap_voltage(line, item)
    if want.kind in ("R", "C"):
        want.tolerance = want.tolerance or rating("tolerance").tolerance
        if want.kind == "R":
            want.power = _most(want.power, rating("power", "powerrating").power)
            want.voltage = None
    if want.kind in ("L", "FB"):
        currents = [
            c
            for c in (
                want.current,
                rating("irmsmin", "irms", "current", "ratedcurrent").current,
                rating("isatmin", "isat").current,
            )
            if c
        ]
        if currents:
            want.current, line.high_current = min(currents), max(currents)
        dcr = rating("dcrmax", "dcr")
        want.dcr = want.dcr or dcr.dcr or (dcr.value if dcr.kind == "R" else None)
        want.tolerance = None
    for name in ("tolerance", "dielectric", "power", "current"):
        if getattr(asked, name):
            setattr(want, name, getattr(asked, name))
    if asked.current:
        line.high_current = asked.current
    if asked.voltage:
        want.voltage = _most(line.volts and line.volts * VOLTAGE_MARGIN, asked.voltage)
    want.typed = []
    return line


def _most(*values: Optional[float]) -> Optional[float]:
    known = [v for v in values if v]
    return max(known) if known else None


def _capacitor_style(item: Item, want: Spec) -> str:
    if "Tantalum" in item.footprint:
        return "tantalum"
    if "CP_Elec" in item.footprint or "CP_Radial" in item.footprint:
        return "electrolytic"
    if want.package in pv.CHIP_METRIC:
        return "mlcc"
    return want.style


def _cap_voltage(line: Line, item: Item) -> None:
    """The voltage across a capacitor, from the names of its two nets."""
    known = [(net, v, why) for net, v, why in item.rails if v is not None]
    unknown = [net for net, v, _ in item.rails if v is None]
    if not item.rails:
        return
    values = [v for _, v, _ in known]
    if unknown and not any(values):
        line.unknown_volts = True
        line.notes.append(
            f"{item.reference}: voltage of {_net(unknown[0])} unknown, rating not checked"
        )
        return
    volts = max(values) - min(values) if len(values) > 1 else abs(values[0])
    top = max(known, key=lambda k: abs(k[1] or 0))
    line.volts = volts
    line.want.voltage = _most(line.want.voltage, volts * VOLTAGE_MARGIN)
    if top[2]:
        line.notes.append(f"{item.reference} on {_net(top[0])} = {volts:g} V ({top[2]})")
    if unknown:
        line.notes.append(f"{item.reference}: other side {_net(unknown[0])} unknown, taken as 0 V")


def _net(name: str) -> str:
    return name.replace("{slash}", "/")


def group_lines(items: Sequence[Item], constraints: Dict[str, str]) -> List[Line]:
    """One line per value and footprint. The strictest member sets the needs, so
    that one part number serves them all."""
    lines: Dict[Tuple[Any, ...], Line] = {}
    for item in items:
        one = need_of(item, constraints.get(item.reference, ""))
        want = one.want
        value = f"{want.value:.5g}" if want.value is not None and not want.words else item.value
        key = (want.kind, value.upper(), item.footprint.upper())
        if key not in lines:
            lines[key] = one
        else:
            _merge(lines[key], one)
    return list(lines.values())


def _merge(line: Line, more: Line) -> None:
    line.items += more.items
    line.notes += more.notes
    a, b = line.want, more.want
    a.voltage, a.current, a.power = (
        _most(a.voltage, b.voltage),
        _most(a.current, b.current),
        _most(a.power, b.power),
    )
    a.tolerance = min((t for t in (a.tolerance, b.tolerance) if t), default=None)
    a.dcr = min((t for t in (a.dcr, b.dcr) if t), default=None)
    if b.dielectric and not pv.dielectric_ok(a.dielectric, b.dielectric):
        a.dielectric = b.dielectric
    line.high_current = max(line.high_current, more.high_current)
    line.volts = max((v for v in (line.volts, more.volts) if v is not None), default=None)
    line.unknown_volts = line.unknown_volts or more.unknown_volts


# --------------------------------------------------------------------------- #
# Checking and choosing
# --------------------------------------------------------------------------- #


@dataclass
class Finding:
    kind: str
    text: str
    hard: bool = True


def check_part(line: Line, part: Dict[str, Any], needed: int) -> List[Finding]:
    """What is wrong with *part* on *line*; hard findings make it unusable."""
    out: List[Finding] = []
    stock = stock_of(part)
    if stock <= 0:
        out.append(Finding("out_of_stock", "out of stock"))
    elif stock < needed:
        out.append(Finding("low_stock", f"stock {stock} is below the {needed} needed"))
    footprint = line.items[0].footprint
    if footprint:
        fit, why = pv.fits(footprint, part.get("package") or "", part.get("mfr_part") or "")
        if fit is False:
            out.append(Finding("package_mismatch", why))
        elif fit is None:
            out.append(Finding("package_unverified", f"fit not verified: {why}", hard=False))
    have, want = spec_of(part), line.want
    if want.kind in pv.UNIT_OF_KIND and want.value is not None:
        if have.value is None:
            out.append(
                Finding("no_data", "value not verified: no data in the catalogue", hard=False)
            )
        elif have.kind != want.kind and {have.kind, want.kind} != {"X", "Y"}:
            out.append(Finding("wrong_value", f"is no {want.kind} but {_data(part)}"))
        elif not pv.same(have.value, want.value):
            unit = pv.UNIT_OF_KIND[want.kind]
            out.append(
                Finding(
                    "wrong_value",
                    f"part is {pv.quantity(have.value, unit)}, drawn {line.items[0].value}",
                )
            )
        else:
            missing = misses(replace(want, package="", style=""), have) or frozenset()
            if line.high_current and max(have.currents or (0,)) < line.high_current * 0.999:
                missing |= {"current"}
            if missing:
                text = shortfall(_ordered(missing), want, have).lstrip("! ")
                rail = (line.volts or 0) * VOLTAGE_MARGIN
                if "voltage" in missing and rail and pv.same(rail, want.voltage):
                    text += f" ({VOLTAGE_MARGIN:g} x {line.volts:g} V)"
                kind = "voltage_low" if "voltage" in missing else "rating_low"
                out.append(Finding(kind, text))
            bias = dc_bias(line, part)
            if bias:
                out.append(Finding("dc_bias", bias, hard=False))
    return out


def _data(part: Dict[str, Any]) -> str:
    return pv.describe(spec_of(part)) or str(part.get("subcategory") or "another part")


def dc_bias(line: Line, part: Dict[str, Any]) -> str:
    have = spec_of(part)
    if (
        line.volts
        and have.style == "mlcc"
        and have.dielectric not in pv.CLASS_1
        and (have.value or 0) >= 9.99e-6
        and have.package in ("0402", "0603")
        and (have.voltage or 0) < 2 * line.volts
    ):
        return (
            f"DC bias: {have.voltage:g} V rating on {line.volts:g} V, below 2x: "
            "much less than the printed capacitance is left"
        )
    return ""


def candidates(engine: PartSearch, line: Line, needed: int) -> List[Dict[str, Any]]:
    """Every part that meets the needs of a passive line, best first."""
    want = replace(line.want, words=[])
    if want.kind == "R":
        want.tolerance = None if want.value == 0 else min(want.tolerance or 1.0, 1.0)
    found = []
    for missing, part in engine.matching(want, needed):
        if missing or stock_of(part) < needed:
            continue
        if line.high_current and max(spec_of(part).currents or (0,)) < line.high_current * 0.999:
            continue
        found.append(part)
    if line.unknown_volts:
        # Nobody knows the voltage: among equals the higher rating is safer.
        found.sort(key=lambda p: (tier(p), stock_of(p) < 10000, -min(spec_of(p).voltage or 0, 50)))
    return found


_COLOURS = ("red", "green", "blue", "white", "yellow", "orange", "amber")


def choose(engine: PartSearch, line: Line, needed: int) -> None:
    """Fill ``part`` and ``others``, or ``decide`` with the reason."""
    want, item = line.want, line.items[0]
    if not item.footprint:
        line.decide = "no footprint assigned, so no package"
    if want.kind in ("R", "C", "Y", "L", "FB") and want.value is not None:
        if not want.package and item.footprint:
            line.decide = f"cannot tell the package from footprint {item.footprint}"
        found = candidates(engine, line, needed)
        if not found and want.kind in ("L", "FB"):
            _nearest_inductors(engine, line, needed)
            return
        if not found:
            asked = _wanted(line)
            line.decide = line.decide or f"no part in stock meets {asked}"
            line.others = [p for m, p in engine.matching(want, needed)][:3]
            return
        if want.kind in ("L", "FB") and not want.current:
            line.others = _different_currents(found)
            line.decide = (
                "current rating not given; choose, or state it: "
                f'constraints {{"{item.reference}": "2A"}}'
            )
            return
        if line.decide:
            line.others = found[:3]
            return
        line.part, line.others = found[0], found[1:3]
        if want.kind == "Y":
            line.notes.append("load capacitance: compare with the drawn capacitors")
        return
    if want.kind == "LED":
        colour = next((c for c in _COLOURS if c in item.value.lower()), "")
        result = engine.search(f"{colour} led", package=want.package or None, limit=3)
        found = result.get("parts", []) if want.package else []
        if colour and found and not line.decide:
            line.part, line.others = found[0], found[1:3]
        else:
            line.others = found
            line.decide = line.decide or "LED colour not given in the value"
        return
    _choose_by_number(engine, line, needed)


def _wanted(line: Line) -> str:
    from commands.part_search import wanted_text

    return wanted_text(replace(line.want, words=[]))


def _different_currents(found: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Up to three parts with rising current rating."""
    out: List[Dict[str, Any]] = []
    best = 0.0
    for part in found:
        current = spec_of(part).current or 0
        if not out or current > best * 1.2:
            out.append(part)
            best = current
    return out[:3]


def _nearest_inductors(engine: PartSearch, line: Line, needed: int) -> None:
    rows = [p for _, p in engine.matching(line.want, needed) if stock_of(p) >= needed]
    rows.sort(key=lambda p: (-(spec_of(p).current or 0), rank(p, needed)))
    line.others = rows[:3]
    line.decide = f"no part in stock meets {_wanted(line)}"
    if line.high_current > (line.want.current or 0):
        line.decide += f" and {pv.quantity(line.high_current, 'A')} peak"


def _choose_by_number(engine: PartSearch, line: Line, needed: int) -> None:
    """Chips, connectors, diodes: by MPN field, value text or footprint name."""
    item = line.items[0]
    texts = [(item.mpn, "MPN"), (item.value, "value")]
    for piece in item.footprint.split(":")[-1].split("_"):
        if re.search(r"[A-Za-z]", piece) and re.search(r"\d", piece) and len(piece) >= 6:
            if not pv.package_of(piece) and not re.match(r"^(P?\d|.*mm$|\d{4}Metric)", piece):
                texts.append((piece, "footprint"))
    for text, origin in texts:
        text = text.strip()
        if len(pv._squash(text)) < 3 or not re.search(r"\d", text):
            continue
        rows, cut = engine.by_mpn(text)
        if cut != text:
            continue
        wrong = [p for p in rows if _fit(item, p) is False]
        rows = [p for p in rows if _fit(item, p) is not False and stock_of(p) >= needed]
        rows.sort(key=lambda p: rank(p, needed))
        if not rows:
            if wrong:
                line.others = wrong[:3]
                line.decide = (
                    f"{text} exists only in {wrong[0].get('package')}, not for the footprint"
                )
                return
            continue
        code = pv._squash(text)
        begins = [p for p in rows if pv._squash(p.get("mfr_part") or "").startswith(code)]
        exact = [p for p in begins if len(pv._squash(p["mfr_part"])) <= len(code) + 3]
        cheaper_tier = begins and exact and tier(begins[0]) < tier(exact[0])
        if exact and origin != "footprint" and len(code) >= 4 and not cheaper_tier:
            line.part, line.others = exact[0], exact[1:3]
            if pv._squash(exact[0]["mfr_part"]) != code:
                line.notes.append(f"{exact[0]['mfr_part']} is {text} with an ordering suffix")
            return
        line.others = (begins or rows)[:3]
        line.decide = line.decide or f"{len(begins or rows)} parts match the {origin} '{text}'"
        return
    line.decide = (
        line.decide or f"no catalogue part matches '{item.mpn or item.value}'"
    ) + f'; give a number: overrides {{"{item.reference}": "C..."}}'


def _fit(item: Item, part: Dict[str, Any]) -> Optional[bool]:
    if not item.footprint:
        return None
    return pv.fits(item.footprint, part.get("package") or "", part.get("mfr_part") or "")[0]


def better_part(
    engine: PartSearch, line: Line, part: Dict[str, Any], needed: int
) -> Optional[Dict[str, Any]]:
    """A Basic or Preferred part that is as good as *part* and meets the line."""
    if tier(part) < 2:
        return None
    if line.unknown_volts:
        want = replace(spec_of(part), currents=(), current=None, power=None, dcr=None)
        for other in candidates(engine, line, needed):
            if tier(other) < 2 and misses(want, spec_of(other)) == frozenset():
                return other
    best = engine.improvements(part, needed)
    if best and not any(f.hard for f in check_part(line, best, needed)):
        return best
    return None


def cheaper_part(
    engine: PartSearch, line: Line, part: Dict[str, Any], needed: int
) -> Optional[Tuple[Dict[str, Any], float]]:
    """An equal part at half the price or less that saves 0.05 USD per board or
    more, with the saving."""
    if spec_of(part).kind not in pv.UNIT_OF_KIND:
        return None
    price = price_at(part, needed)
    for other in engine.alternatives(part["lcsc"], 20, needed).get("alternatives", []):
        cost = price_at(other, needed)
        if not price or cost is None or tier(other) > tier(part) or cost > price / 2:
            continue
        saved = (price - cost) * len(line.items)
        if saved >= 0.05 and not any(f.hard for f in check_part(line, other, needed)):
            return other, saved
    return None


# --------------------------------------------------------------------------- #
# source_schematic_parts
# --------------------------------------------------------------------------- #


def _split_references(table: Any, name: str, known: Iterable[str]) -> Dict[str, str]:
    if not table:
        return {}
    if not isinstance(table, dict):
        raise DesignError(f'{name} must be an object such as {{"L1": "C17701264"}}')
    known = set(known)
    out: Dict[str, str] = {}
    for key, value in table.items():
        for reference in re.split(r"[\s,;]+", str(key).strip()):
            if reference not in known:
                raise DesignError(f"{name}: {reference} is not a part to buy in this schematic")
            out[reference] = str(value).strip()
    return out


def source_schematic_parts(iface: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """The tool: propose (and with ``apply`` write) a part for every line."""
    try:
        engine = _engine(iface.jlcpcb_parts)
        if engine is None:
            return _fail(NO_CATALOGUE)
        boards = int(params.get("quantity") or 5)
        if boards < 1:
            return _fail("quantity is the number of boards, 1 or more")
        root, items, left_out = read_design(params.get("schematicPath", ""))
        known = {i.reference for i in items}
        overrides = _split_references(params.get("overrides"), "overrides", known)
        constraints = _split_references(params.get("constraints"), "constraints", known)
        for reference, text in constraints.items():
            spec = pv.read_text(text)
            if spec.words or not (
                spec.voltage or spec.dielectric or spec.tolerance or spec.current or spec.power
            ):
                raise DesignError(
                    f"constraints: cannot read {text!r} for {reference}; example "
                    '{"C3": "25V X5R", "R1": "0.1%", "L1": "2A"}'
                )
        wanted = params.get("references") or []
        if isinstance(wanted, str):
            wanted = re.split(r"[\s,;]+", wanted.strip())
        unknown = [r for r in wanted if r not in known]
        if unknown:
            raise DesignError(f"references: {', '.join(unknown)} not among the parts to buy")
        if wanted:
            items = [i for i in items if i.reference in set(wanted)]
        lines = _source(
            engine, items, overrides, constraints, boards, bool(params.get("replaceExtended"))
        )
        applied = ""
        if params.get("apply"):
            applied = _apply(iface, root, lines)
        return _sourcing_reply(lines, boards, left_out if not wanted else {}, applied)
    except DesignError as exc:
        return _fail(str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.error(f"source_schematic_parts failed: {exc}", exc_info=True)
        return _fail(f"source_schematic_parts failed: {exc}")


def _source(
    engine: PartSearch,
    items: List[Item],
    overrides: Dict[str, str],
    constraints: Dict[str, str],
    boards: int,
    replace_extended: bool,
) -> List[Line]:
    lines: List[Line] = []
    free: List[Item] = []
    forced: Dict[Tuple[str, str, str], List[Item]] = {}
    for item in items:
        text = overrides.get(item.reference)
        if text is None:
            free.append(item)
        else:
            forced.setdefault((text, item.value, item.footprint), []).append(item)
    for (text, _value, _fp), group in forced.items():
        lines += _override(engine, group, text, constraints, boards)
    for line in group_lines(free, constraints):
        lines += _source_line(engine, line, constraints, boards, replace_extended)
    lines.sort(key=lambda ln: _natural(ln.refs[0]))
    return lines


def _override(
    engine: PartSearch, group: List[Item], text: str, constraints: Dict[str, str], boards: int
) -> List[Line]:
    if re.match(r"^C\d+$", text.upper()):
        line = group_lines(group, constraints)[0]
        line.was = " ".join(sorted({i.number for i in group if i.number}))
        part = engine.manager.get_part_info(text.upper())
        if part is None:
            raise DesignError(f"overrides: {text} for {line.name} is not in the local catalogue")
        line.part = part
        line.notes = ["your choice", *(f.text for f in _findings(line, part, boards)), *line.notes]
        if any(f.kind == "wrong_value" for f in _findings(line, part, boards)):
            value = pv.describe(replace(spec_of(part), tolerance=None, voltage=None, power=None))
            line.notes.append(
                "the value field stays as drawn; to change both use "
                f'overrides {{"{line.refs[0]}": "{value}"}}'
            )
        return [line]
    changed = [replace(i, value=text, number="", mpn="") for i in group]
    line = group_lines(changed, constraints)[0]
    choose(engine, line, len(group) * boards)
    line.new_value = text
    line.was = " ".join(sorted({i.number for i in group if i.number}))
    line.notes.insert(0, f"value changed from {group[0].value} to {text}")
    return [line]


def _findings(line: Line, part: Dict[str, Any], boards: int) -> List[Finding]:
    return check_part(line, part, len(line.items) * boards)


def _source_line(
    engine: PartSearch,
    line: Line,
    constraints: Dict[str, str],
    boards: int,
    replace_extended: bool,
) -> List[Line]:
    """One line, or several when its parts keep different numbers."""
    needed = len(line.items) * boards
    keep: Dict[str, List[Item]] = {}
    rest: List[Item] = []
    reasons: List[str] = []
    for item in line.items:
        if not item.number:
            rest.append(item)
            continue
        if item.number in keep:
            keep[item.number].append(item)
            continue
        part = engine.manager.get_part_info(item.number)
        if part is None:
            reasons.append(f"{item.number} is not in the catalogue")
            rest.append(item)
            continue
        hard = [f.text for f in check_part(line, part, needed) if f.hard]
        better = better_part(engine, line, part, needed) if replace_extended else None
        if hard:
            reasons.append(f"{item.number}: {'; '.join(hard)}")
            rest.append(item)
        elif better:
            reasons.append(f"{item.number} is Extended")
            rest.append(item)
        else:
            keep[item.number] = [item]
    out = []
    if keep and rest:  # the rest joins a number that is there already
        first = min(keep, key=lambda c: tier(engine.manager.get_part_info(c) or {}))
        keep[first] += rest
        rest = []
    if len(keep) > 1:
        reasons.append("same value as another line; replaceExtended or overrides makes them one")
    for number, group in keep.items():
        sub = line if len(keep) == 1 else group_lines(group, constraints)[0]
        sub.part = engine.manager.get_part_info(number)
        sub.was = number
        sub.notes = [*reasons, *sub.notes]
        better = better_part(engine, sub, sub.part or {}, needed) if sub.part else None
        if better:
            sub.notes.insert(
                0,
                (
                    f"Basic instead: {better['lcsc']} (replaceExtended: true, saves "
                    f"{EXTENDED_FEE_USD:g} USD)"
                    if tier(better) == 0
                    else f"Preferred instead: {better['lcsc']} (replaceExtended: true)"
                ),
            )
        cheap = None if better or not sub.part else cheaper_part(engine, sub, sub.part, needed)
        if cheap:
            sub.notes.insert(
                0,
                f"equal and cheaper: {_short(cheap[0], needed)}, saves {money(cheap[1])} USD per "
                f'board (overrides {{"{sub.name}": "{cheap[0]["lcsc"]}"}})',
            )
        sub.others = []  # it is kept; what would be better is in the notes
        out.append(sub)
    if rest:
        choose(engine, line, needed)
        if line.decide and len({_need_key(i, constraints) for i in rest}) > 1:
            # Nothing meets the strictest part: source by need instead.
            split: Dict[Any, List[Item]] = {}
            for item in rest:
                split.setdefault(_need_key(item, constraints), []).append(item)
            for group in split.values():
                sub = group_lines(group, constraints)[0]
                choose(engine, sub, len(group) * boards)
                sub.was = " ".join(sorted({i.number for i in group if i.number}))
                out.append(sub)
        else:
            line.was = " ".join(dict.fromkeys(i.number for i in rest if i.number))
            line.notes = [*reasons, *line.notes]
            if line.part and line.part["lcsc"] in line.was.split():
                line.notes = [n for n in line.notes if n not in reasons]
            _nearest_basic_note(engine, line)
            out.append(line)
    for sub in out:
        if sub.part:
            sub.notes += [f.text for f in _findings(sub, sub.part, boards) if not f.hard]
        if sub.part and sub.was == sub.part["lcsc"]:
            _nearest_basic_note(engine, sub)
    return out


def _need_key(item: Item, constraints: Dict[str, str]) -> Tuple[Any, ...]:
    want = need_of(item, constraints.get(item.reference, "")).want
    return want.voltage, want.dielectric, want.tolerance, want.current


def _nearest_basic_note(engine: PartSearch, line: Line) -> None:
    """An odd resistor value costs a fee; name the Basic neighbour, change nothing."""
    want = line.want
    if not line.part or tier(line.part) < 2 or want.kind != "R" or not want.value:
        return
    near = _nearest(_library(engine, "R", want.package, ("Basic",)), want.value)
    if near:
        have = spec_of(near[0]).value or 0
        error = 100 * (have / want.value - 1)
        if 0 < abs(error) <= 1.0:
            line.notes.append(
                f"nearest Basic value {pv.quantity(have, 'Ω')} {near[0]['lcsc']} ({error:+.2f} %)"
            )


def _short(part: Dict[str, Any], needed: int) -> str:
    """An alternative in a few words."""
    have = spec_of(part)
    words = [part["lcsc"], TIERS[tier(part)]]
    if have.kind in ("L", "FB") and have.currents:
        words.append("/".join(pv.quantity(a, "A") for a in have.currents[:2]))
        if have.dcr:
            words.append(pv.quantity(have.dcr, "Ω"))
    elif have.kind == "C":
        words += [have.dielectric, pv.quantity(have.voltage, "V") if have.voltage else ""]
    elif have.kind == "R":
        words.append(f"±{have.tolerance:g}%" if have.tolerance else "")
    else:
        words.append(str(part.get("mfr_part") or ""))
    price = price_at(part, needed)
    words.append(f"{money(price)} USD" if price is not None else "")
    return " ".join(w for w in words if w)


def _totals(lines: Sequence[Line], boards: int) -> Tuple[str, float, float]:
    """``12 lines, 16 parts: 5 Basic, 7 Extended (21.00 USD fees), parts 6.28 USD ...``"""
    seen: Dict[str, int] = {}
    cost, unpriced = 0.0, 0
    pieces: Dict[str, int] = {}
    for line in lines:
        if line.part:
            code = line.part["lcsc"]
            seen[code] = tier(line.part)
            pieces[code] = pieces.get(code, 0) + len(line.items)
    for line in lines:
        if not line.part:
            continue
        price = price_at(line.part, pieces[line.part["lcsc"]] * boards)
        if price is None:
            unpriced += 1
        else:
            cost += price * len(line.items)
    counts = [sum(tier(ln.part) == i for ln in lines if ln.part) for i in range(3)]
    fees = EXTENDED_FEE_USD * sum(t == 2 for t in seen.values())
    split = [f"{n} {name}" for n, name in zip(counts, TIERS) if n]
    if counts[2]:
        split[-1] += f" ({fees:.2f} USD fees)"
    text = (
        f"{len(lines)} lines, {sum(len(ln.items) for ln in lines)} parts: "
        + ", ".join(split or ["none with a number"])
        + f", parts {cost if cost < 0.1 else round(cost, 2):.{4 if cost < 0.1 else 2}f} USD per board at {boards} boards"
    )
    if unpriced:
        text += f" ({unpriced} without a price)"
    return text, fees, cost


def _sourcing_reply(
    lines: List[Line], boards: int, left_out: Dict[str, List[str]], applied: str
) -> Dict[str, Any]:
    open_lines = [ln for ln in lines if ln.decide or not ln.part]
    done = [ln for ln in lines if ln not in open_lines]
    head, fees, cost = _totals(lines, boards)
    if open_lines:
        verb = "needs" if len(open_lines) == 1 else "need"
        head += f", {len(open_lines)} {verb} your decision"
    out = [head]
    if applied:
        out.append(applied)
    for line in done:
        assert line.part is not None
        needed = len(line.items) * boards
        code = line.part["lcsc"]
        state = "keep" if line.was == code else (f"was {line.was}" if line.was else "new")
        text = f"{line.name}: {part_line(line.part, needed)} | {state}"
        notes = list(dict.fromkeys(line.notes))
        if notes:
            text += " | " + "; ".join(notes)
        if line.others:
            text += " | or " + ", ".join(_short(p, needed) for p in line.others[:2])
        out.append(text)
    if open_lines:
        out.append('needs your decision (then overrides: {"REF": "C-number"}):')
        for line in open_lines:
            needed = len(line.items) * boards
            text = f"{line.name} {line.items[0].value}: {line.decide}"
            notes = list(dict.fromkeys(line.notes))
            if notes:
                text += "; " + "; ".join(notes)
            if line.was:
                text += f"; has {line.was}"
            out.append(text)
            out += [f"  {part_line(p, needed)}" for p in line.others[:3]]
    for reason, references in left_out.items():
        out.append(f"left out, {reason}: {' '.join(references)}")
    if not applied and done and any(ln.was != (ln.part or {}).get("lcsc") for ln in done):
        out.append("nothing written; apply: true writes LCSC, MPN, Manufacturer, JLCPCB_Library")
    return {
        "success": True,
        "lines": [
            {
                "references": ln.refs,
                "value": ln.items[0].value,
                "lcsc": ln.part["lcsc"] if ln.part else None,
                "library": TIERS[tier(ln.part)] if ln.part else None,
                "was": ln.was,
                "alternatives": [p["lcsc"] for p in ln.others],
                "notes": ln.notes,
                "decide": ln.decide,
            }
            for ln in lines
        ],
        "fees_usd": fees,
        "parts_usd_per_board": round(cost, 4),
        "applied": bool(applied),
        "text": "\n".join(out),
    }


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #

_PLACED = re.compile(r"\(symbol\s+\(")
_REFERENCE = re.compile(rf'\(property\s+"Reference"\s+{QUOTED_VALUE}')


def _placed_references(text: str) -> Dict[str, str]:
    """symbol uuid -> the Reference its symbol block shows, for one sheet."""
    out = {}
    for m in _PLACED.finditer(text):
        end = match_paren(text, m.start())
        block = text[m.start() : end + 1]
        name = _REFERENCE.search(block)
        # The symbol's own uuid stands before its properties and pins.
        own = re.search(r'\(uuid\s+"?([0-9a-fA-F-]+)"?\)', block)
        if name and own:
            out[own[1]] = unescape_sexpr_string(name[1])
    return out


def _apply(iface: Any, root: Path, lines: List[Line]) -> str:
    """Write the numbers with the batch edit code, all sheets or none; read back."""
    edits: Dict[str, Dict[str, Any]] = {}
    target: Dict[str, Tuple[Item, Dict[str, str]]] = {}
    skipped = [ln.name for ln in lines if not ln.part or ln.decide]
    for line in lines:
        if not line.part or line.decide:
            continue
        values = {
            "LCSC": line.part["lcsc"],
            "MPN": str(line.part.get("mfr_part") or ""),
            "Manufacturer": str(line.part.get("manufacturer") or ""),
            "JLCPCB_Library": TIERS[tier(line.part)],
        }
        for item in line.items:
            wanted = dict(values)
            for name in item.fields:  # another field with the old number must not contradict
                if name != "LCSC" and name in LCSC_FIELDS:
                    wanted[name] = values["LCSC"]
            change: Dict[str, Any] = {
                "properties": {k: v for k, v in wanted.items() if item.fields.get(k, "") != v}
            }
            if line.new_value:
                change["value"] = line.new_value
            if change["properties"] or line.new_value:
                edits[item.uuid] = change
                target[item.uuid] = (item, {**wanted, "": line.new_value})
    tail = f"; not written, needs your decision: {', '.join(skipped)}" if skipped else ""
    if not edits:
        return "nothing to write: every field is as proposed" + tail

    originals: Dict[Path, bytes] = {}
    updated: Dict[Path, Tuple[str, str]] = {}
    left = set(edits)
    for sheet in sheet_tree(root):
        text, newline = read_text_preserve_newline(sheet)
        shown = _placed_references(text)
        here = {shown[u]: edits[u] for u in edits if u in shown}
        if not here:
            continue
        left -= set(shown)
        originals[sheet] = sheet.read_bytes()
        updated[sheet] = (_edited_copy(iface, sheet, text, here), newline)
    if left:
        names = ", ".join(sorted(target[u][0].reference for u in left))
        raise DesignError(f"nothing written: {names} not found in the sheet files")
    try:
        for sheet, (text, newline) in updated.items():
            write_text_atomic(sheet, text, newline)
        wrong = _read_back(root, target)
    except Exception as exc:
        wrong = str(exc) or type(exc).__name__
    if wrong:
        for sheet, data in originals.items():
            _restore(sheet, data)
        raise DesignError(f"nothing written, all sheets are as before: {wrong}")
    names = ", ".join(s.name for s in updated)
    return f"written and read back: {len(edits)} parts in {names}{tail}"


def _edited_copy(iface: Any, sheet: Path, text: str, components: Dict[str, Any]) -> str:
    """The sheet's text after the existing batch edit ran on a copy beside it."""
    handle, name = tempfile.mkstemp(suffix=".tmp", prefix=f".{sheet.name}.", dir=sheet.parent)
    os.close(handle)
    copy = Path(name)
    try:
        copy.write_text(text, encoding="utf-8", newline="")
        result = iface.batch_commands.batch_edit_schematic_components(
            {"schematicPath": str(copy), "components": components}
        )
        if not result.get("success"):
            first = (result.get("errors") or [{}])[0]
            raise DesignError(
                f"nothing written: {first.get('reference')}: {first.get('error', result)}"
            )
        return copy.read_text(encoding="utf-8")
    finally:
        copy.unlink(missing_ok=True)


def _restore(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".mcp-tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def _read_back(root: Path, target: Dict[str, Tuple[Item, Dict[str, str]]]) -> str:
    """ "" when KiCad's netlist now shows every written field, else what differs."""
    netlist = export_netlist(resolve_kicad_cli() or "", str(root))
    if netlist is None:
        return "KiCad cannot read the changed schematic"
    for comp in netlist.components:
        if comp["uuid"] not in target:
            continue
        _item, wanted = target[comp["uuid"]]
        for name, value in wanted.items():
            have = comp["fields"].get(name, "") if name else comp["value"]
            if (name or value) and have != value:
                return f"{comp['reference']} {name or 'Value'} reads {have!r}, not {value!r}"
    return ""


# --------------------------------------------------------------------------- #
# audit_bom
# --------------------------------------------------------------------------- #


def bom_items(rows: Sequence[Dict[str, Any]]) -> List[Item]:
    """The rows of a BOM file as parts, one per designator."""
    items = []
    for row in rows:
        for reference in re.split(r"[\s,;]+", str(row.get("designator") or "").strip()):
            if reference:
                items.append(
                    Item(
                        reference=reference,
                        value=str(row.get("value") or ""),
                        footprint=str(row.get("footprint") or ""),
                        number=str(row.get("lcsc") or "").upper(),
                        mpn=str(row.get("mpn") or ""),
                    )
                )
    return items


_ISSUE_ORDER = (
    "missing_designator",
    "duplicate_designators",
    "lcsc_not_found",
    "out_of_stock",
    "package_mismatch",
    "wrong_value",
    "voltage_low",
    "rating_low",
    "low_stock",
    "missing_lcsc",
    "missing_footprint",
    "split_numbers",
    "dc_bias",
    "package_unverified",
    "no_data",
    "cheaper_tier",
    "cheaper_part",
    "extended_part",
)


def audit_items(
    manager: Any,
    items: Sequence[Item],
    boards: int = 1,
    nets_known: bool = True,
    nameless_rows: int = 0,
) -> Dict[str, Any]:
    """Check the numbers a design has. ``issues`` for programs, ``text`` to read."""
    engine = _engine(manager)
    issues: List[Dict[str, Any]] = []

    def add(kind: str, reference: str, detail: str, **extra: Any) -> None:
        issues.append({"kind": kind, "reference": reference, "detail": detail, **extra})

    if nameless_rows:
        add("missing_designator", "", f"{nameless_rows} rows without a designator")
    counts: Dict[str, int] = {}
    for item in items:
        counts[item.reference] = counts.get(item.reference, 0) + 1
    twice = [r for r, n in counts.items() if n > 1]
    if twice:
        add(
            "duplicate_designators",
            " ".join(twice),
            "listed more than once",
            references=twice,
        )
    lines: List[Line] = []
    for group in group_lines(items, {}):
        by_number: Dict[str, List[Item]] = {}
        for item in group.items:
            by_number.setdefault(item.number, []).append(item)
        numbers = [n for n in by_number if n]
        if len(numbers) > 1:
            listed = ", ".join(
                f"{n} on {' '.join(i.reference for i in by_number[n])}" for n in numbers
            )
            add(
                "split_numbers",
                group.name,
                f"same value and footprint, different numbers: {listed}; "
                "one number saves a line and maybe a fee",
            )
        for number, members in by_number.items():
            line = group if len(by_number) == 1 else group_lines(members, {})[0]
            line.was = number
            lines.append(line)
            if not line.items[0].footprint:
                add("missing_footprint", line.name, "no footprint")
            if not number:
                add("missing_lcsc", line.name, f"{line.items[0].value}: no LCSC number")
            elif engine is not None:
                _audit_line(engine, line, number, boards, add)
    issues.sort(key=lambda i: _ISSUE_ORDER.index(i["kind"]))
    head, fees, cost = _totals(lines, boards)
    problems = [
        i
        for i in issues
        if _ISSUE_ORDER.index(i["kind"]) < _ISSUE_ORDER.index("package_unverified")
    ]
    savings = [i for i in issues if i["kind"] == "cheaper_tier"]
    extended = [i for i in issues if i["kind"] == "extended_part"]
    unsure = [i for i in issues if i["kind"] in ("package_unverified", "no_data")]
    if engine is None:
        verdict = f"not verified: {NO_CATALOGUE}. {len(problems)} problems found without it"
        head = f"{len(lines)} lines, {len(items)} parts"
    else:
        plural = "" if len(problems) == 1 else "s"
        verdict = f"{len(problems)} problem{plural}" if problems else "no problem"
    out = [f"{verdict}; {head}"]
    out += [_issue_text(i) for i in problems]
    if savings:
        saved = EXTENDED_FEE_USD * len({i["lcsc"] for i in savings})
        out.append(
            f"Extended although as good without a fee exists ({saved:.2f} USD per order; "
            "source_schematic_parts with replaceExtended: true changes them):"
        )
        out += [_issue_text(i) for i in savings]
    out += [_issue_text(i) for i in issues if i["kind"] == "cheaper_part"]
    if extended:
        out.append(
            "Extended, no Basic or Preferred equal: "
            + ", ".join(f"{i['reference']} {i['lcsc']}" for i in extended)
        )
    if unsure:
        out.append("not verified:")
        out += [_issue_text(i) for i in unsure]
    unknown = [n for ln in lines if ln.unknown_volts for n in ln.notes if "unknown" in n]
    if unknown:
        out += unknown
    if not nets_known:
        out.append("capacitor ratings against rails not checked: a CSV has no nets (schematicPath)")
    return {
        "success": True,
        "rows_checked": len(lines),
        "issues": issues,
        "estimated_component_cost_usd": round(cost * boards, 2) if engine else None,
        "extended_fees_usd": fees,
        "quantity_assumed": boards,
        "text": "\n".join(out),
    }


def _issue_text(issue: Dict[str, Any]) -> str:
    code = f" {issue['lcsc']}" if issue.get("lcsc") else ""
    return f"{issue['reference']}{code}: {issue['detail']}".lstrip(": ")


def _audit_line(engine: PartSearch, line: Line, number: str, boards: int, add: Any) -> None:
    part = engine.manager.get_part_info(number)
    if part is None:
        add(
            "lcsc_not_found",
            line.name,
            "not in the catalogue: mistyped, or sold out when the catalogue was made",
            lcsc=number,
        )
        return
    line.part = part
    needed = len(line.items) * boards
    for finding in check_part(line, part, needed):
        add(finding.kind, line.name, finding.text, lcsc=number)
    if tier(part) < 2:
        return
    better = better_part(engine, line, part, needed)
    cheap = None if better else cheaper_part(engine, line, part, needed)
    if cheap:
        add(
            "cheaper_part",
            line.name,
            f"equal and cheaper: {_short(cheap[0], needed)}, saves {money(cheap[1])} USD per board",
            lcsc=number,
            better=cheap[0]["lcsc"],
        )
    if better:
        add(
            "cheaper_tier",
            line.name,
            f"use {part_line(better, needed)}, saves {EXTENDED_FEE_USD:g} USD",
            lcsc=number,
            better=better["lcsc"],
        )
    else:
        add("extended_part", line.name, "no Basic or Preferred equal", lcsc=number)


# --------------------------------------------------------------------------- #
# find_standard_values
# --------------------------------------------------------------------------- #


def _library(
    engine: PartSearch, kind: str, package: str, tiers: Sequence[str]
) -> List[Dict[str, Any]]:
    """The Basic (or Preferred) parts of a kind in a package, best one per value."""
    marks = ",".join("?" * len(tiers))
    best: Dict[str, Dict[str, Any]] = {}
    for part in engine.rows(where=[(f"library_type IN ({marks})", list(tiers))]):
        spec = spec_of(part)
        if spec.kind != kind or spec.package != package or not spec.value:
            continue
        if kind == "C" and spec.style != "mlcc":
            continue
        key = f"{spec.value:.5g}"
        if key not in best or rank(part, 100) < rank(best[key], 100):
            best[key] = part
    return sorted(best.values(), key=lambda p: spec_of(p).value or 0)


def _nearest(parts: Sequence[Dict[str, Any]], value: float) -> List[Dict[str, Any]]:
    return sorted(parts, key=lambda p: abs(math.log((spec_of(p).value or 1e-30) / value)))


def _number(params: Dict[str, Any], name: str, unit: str) -> Optional[float]:
    raw = params.get(name)
    if raw in (None, ""):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    try:
        return float(str(raw))
    except ValueError:
        pass
    spec = pv.read_text(raw, "R" if unit == "Ω" else "")
    value = spec.voltage if unit == "V" else spec.value
    if value is None:
        raise DesignError(f"{name}: cannot read {raw!r}")
    return value


def find_standard_values(manager: Any, params: Dict[str, Any]) -> Dict[str, Any]:
    """Divider pairs, or the nearest single values, among the parts without a fee."""
    engine = _engine(manager)
    if engine is None:
        return _fail(NO_CATALOGUE)
    try:
        package = pv.package_of(str(params.get("package") or "0402"))
        if package not in pv.CHIP_METRIC:
            return _fail("package must be a chip size such as 0402, 0603 or 0805")
        limit = max(1, int(params.get("limit") or 5))
        if params.get("value"):
            return _single_value(engine, str(params["value"]), package, limit)
        output, reference = _number(params, "outputVoltage", "V"), _number(
            params, "referenceVoltage", "V"
        )
        ratio = _number(params, "ratio", "")
        if output and reference:
            ratio = output / reference
        if not ratio or ratio <= 1:
            return _fail(
                "give value, or outputVoltage above referenceVoltage, or ratio = Vout/Vref above 1; "
                'examples {"outputVoltage": 3.3, "referenceVoltage": 0.596} or {"value": "22.1k"}'
            )
        return _divider(engine, params, ratio, reference, package, limit)
    except DesignError as exc:
        return _fail(str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.error(f"find_standard_values failed: {exc}", exc_info=True)
        return _fail(f"find_standard_values failed: {exc}")


def _amps(volts: float, ohms: Optional[float]) -> str:
    return pv.quantity(float(f"{volts / (ohms or 1):.2g}"), "A")


def _single_value(engine: PartSearch, text: str, package: str, limit: int) -> Dict[str, Any]:
    want = pv.read_text(text)
    if want.kind not in ("R", "C") or not want.value:
        return _fail(
            f"value: cannot read {text!r} as a resistor or capacitor; examples 22.1k, 56pF"
        )
    unit = pv.UNIT_OF_KIND[want.kind]
    want.package = package
    lines, found = [], []
    for tiers in (("Basic",), ("Preferred",)):
        parts = [
            p
            for p in _library(engine, want.kind, package, tiers)
            if not want.voltage or (spec_of(p).voltage or 0) >= want.voltage
        ]
        near = _nearest(parts, want.value)
        near = near[: limit if tiers == ("Basic",) else 2]
        near = near[:1] + [
            p for p in near[1:] if abs(math.log((spec_of(p).value or 1) / want.value)) < 0.25
        ]
        for part in near:
            error = 100 * ((spec_of(part).value or 0) / want.value - 1)
            found.append(part)
            lines.append(f"{error:+.2f} % {part_line(part)}")
    exact = [p for p in found if pv.same(spec_of(p).value, want.value)]
    asked = f"{pv.quantity(want.value, unit)} {package}"
    head = (
        f"{asked} exists as {TIERS[tier(exact[0])]}: {exact[0]['lcsc']}"
        if exact
        else f"{asked} is not a Basic or Preferred part; nearest values:"
    )
    if not exact:
        other = [p for missing, p in engine.matching(want) if not missing]
        if other:
            lines.append(f"exact: {part_line(other[0])}")
    return {
        "success": True,
        "values": [p["lcsc"] for p in found],
        "text": "\n".join([head, *lines]),
    }


def _divider(
    engine: PartSearch,
    params: Dict[str, Any],
    ratio: float,
    reference: Optional[float],
    package: str,
    limit: int,
) -> Dict[str, Any]:
    low = _number(params, "minTotal", "Ω") or 10e3
    high = _number(params, "maxTotal", "Ω") or 1e6
    fixed_top, fixed_bottom = _number(params, "top", "Ω"), _number(params, "bottom", "Ω")
    parts = _library(engine, "R", package, ("Basic", "Preferred"))
    pairs = []
    for top in parts:
        r1 = spec_of(top).value or 0
        if fixed_top and not pv.same(r1, fixed_top):
            continue
        for bottom in parts:
            r2 = spec_of(bottom).value or 0
            if fixed_bottom and not pv.same(r2, fixed_bottom):
                continue
            if not low <= r1 + r2 <= high:
                continue
            got = 1 + r1 / r2
            error = 100 * (got / ratio - 1)
            pairs.append((max(tier(top), tier(bottom)), error, r1 + r2, got, top, bottom))
    # Within 0.1 % of each other the one nearest to 100k in total: little
    # current, and still low against the input current of a feedback pin.
    pairs.sort(key=lambda p: (round(abs(p[1]) / 0.1), abs(math.log10(p[2] / 1e5))))
    close = [p for p in pairs if abs(p[1]) <= 1.0]
    pairs = close or pairs[:3]
    basic = [p for p in pairs if p[0] == 0][:limit]
    mixed = [p for p in pairs if p[0] == 1 and (not basic or abs(p[1]) < abs(basic[0][1]))][:2]
    if not basic and not mixed:
        return _fail(
            f"no pair of Basic or Preferred {package} resistors between "
            f"{pv.quantity(low, 'Ω')} and {pv.quantity(high, 'Ω')} in total"
            + (" with the fixed resistor given" if fixed_top or fixed_bottom else "")
        )

    def text(pair: Any) -> str:
        level, error, total, got, top, bottom = pair
        value = f"{got * reference:.4g} V" if reference else f"ratio {got:.4g}"
        current = f", {_amps(reference, spec_of(bottom).value)}" if reference else ""
        names = f"{top['lcsc']} / {bottom['lcsc']}"
        kind = "both Basic" if level == 0 else f"{TIERS[tier(top)]} / {TIERS[tier(bottom)]}"
        return (
            f"{pv.quantity(spec_of(top).value, 'Ω')} over {pv.quantity(spec_of(bottom).value, 'Ω')}"
            f" = {value} ({error:+.2f} %) | {names} {kind} | total {pv.quantity(total, 'Ω')}{current}"
        )

    aim = f"{ratio * reference:g} V from {reference:g} V" if reference else f"ratio {ratio:g}"
    lines = [f"{aim}, {package}, top (output to feedback) over bottom (feedback to ground):"]
    lines += [text(p) for p in basic]
    if mixed:
        lines += ["closer with a Preferred part:"] + [text(p) for p in mixed]
    spread = 2 * (1 - 1 / ratio)
    lines.append(
        f"1 % resistors move the output by up to {spread:.1f} %; the reference adds its own"
    )
    return {
        "success": True,
        "pairs": [
            {
                "top": p[4]["lcsc"],
                "bottom": p[5]["lcsc"],
                "result": p[3] * (reference or 1),
                "errorPercent": round(p[1], 3),
            }
            for p in [*basic, *mixed]
        ],
        "text": "\n".join(lines),
    }
