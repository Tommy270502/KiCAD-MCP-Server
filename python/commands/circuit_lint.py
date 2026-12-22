"""``lint_circuit``: electrical mistakes that ERC does not see.

ERC compares pin types. It says nothing about a supply pin that is reached only
through a capacitor, a feedback pin on ground, a reset without its capacitor or a
missing USB-C resistor. These rules do, on KiCad's own connectivity of the whole
project (``circuit_model``).

A false alarm costs the caller more than a missed hint, so a rule that cannot
decide stays silent or gives a note that says what is unknown.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from commands.circuit_facts import (
    BOOT_PIN,
    ENABLE_PIN,
    FEEDBACK_PIN,
    GROUND_PIN,
    RESET_PIN,
    SUPPLY_PIN,
    SWITCH_PIN,
    far_nets,
    floats_on_output,
    is_esp,
    is_fixed,
    is_ground,
    is_low_active,
    is_negative,
    is_open,
    is_regulator,
    is_supply,
    is_supply_input,
    is_switcher,
    kind,
    net_voltage,
    number,
    others,
    pack_far,
    pin_key,
    reference_voltage,
    voltage_of,
)
from commands.circuit_model import Circuit, CircuitError, Net, Part, Pin, clean_name, load_circuit

logger = logging.getLogger("kicad_interface")

SEVERITIES = ("error", "warning", "note")


@dataclass
class Finding:
    rule: str
    severity: str
    where: str  # "U2.3 VIN" or "/Power/ (50.8, 97.79)"
    sheet: str
    what: str
    todo: str
    refs: Tuple[str, ...] = ()

    def line(self) -> str:
        sheet = f" [sheet {self.sheet}]" if self.sheet else ""
        return f"{self.severity} {self.rule} {self.where}{sheet}: {self.what} FIX: {self.todo}"


def _num(value: float) -> str:
    return f"{round(value, 4):g}"


def _volts(value: float) -> str:
    return f"{round(value, 2):g} V"


def _spot(at: Tuple[float, float]) -> str:
    return f"({_num(at[0])}, {_num(at[1])})"


def _natural(text: str) -> List[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", text)]


def _list(items: Iterable[str], limit: int = 12) -> str:
    """``R1, R2 and 5 more``: a cut list always says so."""
    found = sorted(set(items), key=_natural)
    if len(found) <= limit:
        return ", ".join(found)
    return ", ".join(found[:limit]) + f" and {len(found) - limit} more"


def _pins(pins: Iterable[Pin], limit: int = 6) -> str:
    return _list((p.label for p in pins), limit)


def _net(net: Net) -> str:
    return f"net {clean_name(net.short)}"


# --------------------------------------------------------------------------- #
# Rules
# --------------------------------------------------------------------------- #

_PASS = ("L", "FB", "D", "TVS", "F", "SW", "JP", "Q", "FET", "T", "RELAY", "RPACK")
_NOT_A_SOURCE = ("C", "MECH", "R", *_PASS)


class Linter:
    def __init__(self, circuit: Circuit, vref: Optional[Dict[str, float]] = None):
        self.circuit = circuit
        self.vref = {str(k): float(v) for k, v in (vref or {}).items()}
        self.found: List[Finding] = []
        self.facts: List[str] = []  # things computed and found right
        self.parts = [p for p in circuit.parts if not p.dnp]
        self.ics = [p for p in self.parts if kind(p) == "IC"]
        self.supplied: Dict[Net, Tuple[bool, Set[Net]]] = {}

    def add(
        self,
        rule: str,
        severity: str,
        where: Any,
        what: str,
        todo: str,
        sheet: Optional[str] = None,
        refs: Sequence[str] = (),
    ) -> None:
        if isinstance(where, Pin):
            text, sheet, refs = where.label, where.part.sheet, (where.part.ref, *refs)
        elif isinstance(where, Part):
            text, sheet, refs = where.ref, where.sheet, (where.ref, *refs)
        else:
            text = str(where)
        self.found.append(Finding(rule, severity, text, sheet or "", what, todo, tuple(refs)))

    def run(self) -> List[Finding]:
        for name in RULES:
            getattr(self, name)()
        order = {s: i for i, s in enumerate(SEVERITIES)}
        self.found.sort(key=lambda f: (order[f.severity], f.rule, _natural(f.where)))
        return self.found

    # -- supplies ------------------------------------------------------------ #

    def _source(self, start: Net) -> Tuple[bool, Set[Net]]:
        """Whether direct current can reach *start*, and the nets it could come through."""
        seen: Set[Net] = set()
        queue = [(start, True)]
        found = False
        while queue:
            net, direct = queue.pop()
            if net in seen or is_ground(net):
                continue
            seen.add(net)
            if net.flagged:
                found = True
            for pin in net.pins:
                k = kind(pin.part)
                if k == "R":
                    value = number(pin.part.value)
                    if value is None or value < 1000:
                        queue += [(p.net, False) for p in others(pin.part, pin)]
                elif k in _PASS:
                    queue += [(p.net, direct) for p in others(pin.part, pin)]
                elif k in _NOT_A_SOURCE:
                    continue
                elif pin.type == "power_out" or k not in ("IC", "LED_IC", "ESD", "OSC", "XTAL"):
                    found = True
                elif direct and pin.type in ("output", "passive", "bidirectional", "tri_state"):
                    # A bidirectional pin is a source only for a net it alone could feed.
                    found = (
                        found or pin.type != "bidirectional" or not SUPPLY_PIN.match(pin_key(pin))
                    )
        return found, seen

    def supply_source(self) -> None:
        done: Set[Net] = set()
        for net in self.circuit.nets:
            if net in done or is_ground(net):
                continue
            needy = [p for p in net.pins if is_supply_input(p) and kind(p.part) in ("IC", "OSC")]
            if not needy:
                continue
            if len(net.pins) == 1 and is_open(needy[0]):
                if not needy[0].marked:
                    self.add(
                        "supply_source",
                        "error",
                        needy[0],
                        "this supply pin is connected to nothing.",
                        "wire it to its supply rail.",
                    )
                continue
            found, reach = self._source(net)
            done |= reach
            users = [
                p for n in reach for p in n.pins if is_supply_input(p) and kind(p.part) == "IC"
            ]
            real = [p for p in needy if SUPPLY_PIN.match(pin_key(p))]
            if not real and not is_supply(net):
                continue  # typed as a supply input, but not named like one
            if found:
                self._only_a_flag(net, reach, real)
                continue
            series = [
                (part, far)
                for part, far in far_nets(net, "C")
                if not is_ground(far) and (is_supply(far) or self._source(far)[0])
            ]
            first = needy[0]
            if series:
                part, far = series[0]
                self.add(
                    "supply_source",
                    "error",
                    first,
                    f"it is fed only through capacitor {part.ref}: {part.ref} sits in series "
                    f"between {_net(far)} and this pin, and a capacitor passes no direct current, "
                    "so the chip gets no supply.",
                    f"wire {clean_name(far.short) if far.named else 'the supply'} directly to "
                    f"{first.label}, and connect the other end of {part.ref} to ground.",
                    refs=(part.ref,),
                )
                continue
            what = (
                "only capacitors and supply pins are"
                if any(kind(p.part) == "C" for p in net.pins)
                else "no source is"
            )
            self.add(
                "supply_source",
                "error",
                f"{_pins(users or needy)}",
                f"nothing feeds {_net(net)}: {what} on it (no regulator output, connector, "
                "inductor, diode, switch or PWR_FLAG).",
                "wire it to the source. If it comes from outside through something without a "
                "power pin, add one PWR_FLAG.",
                sheet=first.part.sheet,
                refs=[p.part.ref for p in users or needy],
            )

    def _only_a_flag(self, net: Net, reach: Set[Net], needy: List[Pin]) -> None:
        """A PWR_FLAG that silences ERC on a net which nothing feeds."""
        if not needy or not any(n.flagged for n in reach):
            return
        if any(kind(p.part) != "C" and p not in needy for n in reach for p in n.pins):
            return
        if any(not s.is_flag for n in reach for s in n.symbols):
            return
        self.add(
            "supply_source",
            "warning",
            needy[0],
            f"a PWR_FLAG says {_net(net)} is fed from outside, but only capacitors and supply "
            "pins are on it; the flag silences ERC and feeds nothing.",
            "wire the net to its real source (connector or regulator output).",
        )

    def supply_on_ground(self) -> None:
        for part in self.ics:
            for pin in part.pins:
                main = re.match(r"^(?:[ADP]?V(?:CC|DD|IN)\d?|IN|VI|V\+|\+?\d+V\d*)$", pin_key(pin))
                if main and pin.type == "power_in" and is_ground(pin.net):
                    self.add(
                        "supply_on_ground",
                        "error",
                        pin,
                        "this supply pin is on ground.",
                        "find the wire that joins it to ground, delete it, and wire the pin to "
                        "its supply.",
                    )

    def shorted_part(self) -> None:
        for part in self.parts:
            if kind(part) not in ("R", "C", "L", "FB", "LED", "D", "XTAL", "F"):
                continue
            nets = {p.net for p in part.pins}
            if len(part.pins) != 2 or len(nets) != 1 or number(part.value) == 0:
                continue
            net = next(iter(nets))
            self.add(
                "shorted_part",
                "error",
                part,
                f"both pins are on {_net(net)}: a wire runs through or around the part, so it "
                "does nothing.",
                f"delete the wire that crosses {part.ref} and end the wires at its pins.",
            )

    def decoupling(self) -> None:
        missing: Dict[Net, List[Pin]] = defaultdict(list)
        for part in self.ics:
            if is_switcher(part):
                continue  # converter_caps
            grounds = [p.net for p in part.pins if GROUND_PIN.match(pin_key(p))]
            for pin in part.pins:
                if not is_supply_input(pin) or not SUPPLY_PIN.match(pin_key(pin)):
                    continue
                net = pin.net
                if is_ground(net) or net in grounds or len(net.pins) < 2:
                    continue
                if any(p.type == "power_out" and p.part is part for p in net.pins):
                    continue
                far = [f for _, f in far_nets(net, "C")]
                if far and any(is_ground(f) or f in grounds or is_supply(f) for f in far):
                    continue
                if far and not any(n.named for n in far):
                    continue
                missing[net].append(pin)
        for net, pins in missing.items():
            self.add(
                "decoupling",
                "warning",
                _pins(pins),
                f"no capacitor from {_net(net)} to ground.",
                "add 100 nF from this net to ground for each chip, next to the pin (see the "
                "datasheet for more).",
                sheet=pins[0].part.sheet,
                refs=[p.part.ref for p in pins],
            )

    def _has_cap(self, net: Net, grounds: Sequence[Net]) -> bool:
        return any(is_ground(f) or f in grounds for _, f in far_nets(net, "C"))

    def converter_caps(self) -> None:
        for part in self.parts:
            if not is_regulator(part) or kind(part) != "IC":
                continue
            grounds = [p.net for p in part.pins if GROUND_PIN.match(pin_key(p))]
            switching = is_switcher(part)
            inputs = {
                p.net: p
                for p in part.pins
                if is_supply_input(p)
                and re.match(r"^P?V?IN[P\d]?$|^PVIN|^VCC$|^VI$|^\+VIN$", pin_key(p))
            }
            if switching:
                for net, pin in inputs.items():
                    if is_ground(net) or len(net.pins) < 2 or self._has_cap(net, grounds):
                        continue
                    self.add(
                        "converter_caps",
                        "error",
                        pin,
                        "a switching converter without an input capacitor: none goes from this "
                        "net to ground.",
                        "add the input capacitor from the datasheet between this pin and ground.",
                    )
            outputs: Dict[Net, str] = {}
            if switching:
                for pin in part.pins:
                    if not SWITCH_PIN.match(pin_key(pin)):
                        continue
                    for coil, far in far_nets(pin.net, "L", "D"):
                        if far not in inputs and not is_ground(far):
                            outputs[far] = coil.ref
            else:
                for pin in part.pins:
                    if pin.type == "power_out" and re.match(r"^V?O(?:UT)?\d?$", pin_key(pin)):
                        outputs[pin.net] = pin.label
            for net, source in outputs.items():
                if len(net.pins) < 2 or is_ground(net) or self._has_cap(net, grounds):
                    continue
                if any(kind(p.part) in ("L", "FB", "JP") for p in net.pins) and not switching:
                    continue
                if switching and self._filtered(net, grounds):
                    continue
                self.add(
                    "converter_caps",
                    "error" if switching else "warning",
                    f"{part.ref} output" + (f" ({_net(net)})" if net.named else ""),
                    f"no output capacitor: none goes from the net behind {source} to ground.",
                    "add the output capacitor from the datasheet between this net and ground.",
                    sheet=part.sheet,
                    refs=(part.ref,),
                )

    def _filtered(self, net: Net, grounds: Sequence[Net]) -> bool:
        """A capacitor one more low-value part away (sense resistor, bead, second coil)."""
        return any(self._has_cap(f, grounds) for _, f in far_nets(net, "R", "FB", "L", "JP", "D"))

    # -- regulators ---------------------------------------------------------- #

    def _chain(self, net: Net, start: Part) -> Tuple[Optional[float], Net, List[str]]:
        """Follow resistors in series from *start* away from *net*."""
        total, refs, here, part = 0.0, [], net, start
        while True:
            value = number(part.value)
            if value is None:
                return None, here, refs
            total += value
            refs.append(part.ref)
            pin = next(p for p in part.pins if p.net is here)
            here = others(part, pin)[0].net
            onward = [p for p in here.pins if kind(p.part) == "R" and p.part.ref not in refs]
            if len(here.pins) != 2 or len(onward) != 1 or here.named:
                return total, here, refs
            part = onward[0].part

    def feedback(self) -> None:
        for part in self.parts:
            if not is_regulator(part):
                continue
            for pin in part.pins:
                key = pin_key(pin)
                if FEEDBACK_PIN.match(key):
                    self._feedback_pin(part, pin)

    def _feedback_pin(self, part: Part, pin: Pin) -> None:
        net = pin.net
        vref = self.vref.get(part.ref, reference_voltage(part))
        fixed = is_fixed(part)
        outputs = self._outputs(part)
        inputs = [p.net for p in part.pins if is_supply_input(p) and p.net is not net]
        if is_open(pin):
            if not pin.marked and not fixed:
                self.add(
                    "feedback",
                    "error",
                    pin,
                    "the feedback pin is open, so the output voltage is not controlled.",
                    "connect it to the middle of a divider from the output to ground.",
                )
            return
        if is_ground(net):
            if part.symbol.startswith("MAX") or "ADJ/GND" in clean_name(pin.name):
                return  # dual-mode parts select a preset output this way
            if re.search(r"ADJ", pin_key(pin)) and part.lib == "Regulator_Linear":
                volts = vref or 1.25
                named = [v for v in (net_voltage(o) for o in outputs) if v is not None]
                if named and abs(named[0] - volts) < 0.1 * volts:
                    return
                self.add(
                    "feedback",
                    "warning",
                    pin,
                    f"the adjust pin is on ground, which sets the output to about {_volts(volts)}.",
                    "for another voltage put a divider from the output to ground and connect "
                    "its middle here.",
                )
                return
            shorts = [r.ref for r in self.parts if kind(r) == "R" and self._both_on(r, net)]
            hint = f" ({', '.join(shorts[:3])} is shorted by a wire)" if shorts else ""
            self.add(
                "feedback",
                "error",
                pin,
                f"the feedback pin is shorted to ground{hint}: the converter sees 0 V and drives "
                "its output to the maximum.",
                "delete the wire that joins it to ground; only the lower divider resistor may "
                "go from this pin to ground.",
            )
            return
        if net in outputs:
            if fixed:
                return
            if vref is None:
                self.add(
                    "feedback",
                    "note",
                    pin,
                    f"it is tied straight to the output ({_net(net)}). Right for a fixed-voltage "
                    "part; an adjustable part would then give its reference voltage.",
                    f'check the datasheet, or pass vref {{"{part.ref}": <volts>}}.',
                )
                return
            named_v = net_voltage(net)
            if named_v is not None and abs(named_v - vref) > 0.1 * vref:
                self.add(
                    "feedback",
                    "error",
                    pin,
                    f"it is tied straight to the output, so the output is {_volts(vref)}, not "
                    f"{_volts(named_v)} as {_net(net)} says.",
                    "put a divider from the output to ground and connect its middle here.",
                )
            return
        if net in inputs:
            self.add(
                "feedback",
                "error",
                pin,
                f"the feedback pin is on the supply ({_net(net)}): the converter sees too high a "
                "voltage and stays off.",
                "connect it to the middle of a divider from the output to ground.",
            )
            return
        self._divider(part, pin, vref, fixed, outputs)

    def _both_on(self, part: Part, net: Net) -> bool:
        return len(part.pins) == 2 and all(p.net is net for p in part.pins)

    def _outputs(self, part: Part) -> List[Net]:
        found: List[Net] = []
        for pin in part.pins:
            key = pin_key(pin)
            if SWITCH_PIN.match(key):
                found += [
                    f for _, f in far_nets(pin.net, "L", "D") if not is_ground(f) and f not in found
                ]
            elif re.match(r"^V?O(?:UT)?\d?(?:/TAB)?$", key):
                found.append(pin.net)
        return found

    def _divider(
        self, part: Part, pin: Pin, vref: Optional[float], fixed: bool, outputs: List[Net]
    ) -> None:
        lower: List[Tuple[float, List[str]]] = []
        upper: List[Tuple[float, List[str], Net]] = []
        for p in pin.net.pins:
            if kind(p.part) != "R" or p.part.dnp or len(p.part.pins) != 2:
                continue
            total, end, refs = self._chain(pin.net, p.part)
            if total is None:
                return
            if is_ground(end):
                lower.append((total, refs))
            else:
                upper.append((total, refs, end))
        if len(upper) != 1 or not lower:
            return
        top, top_refs, out = upper[0]
        if outputs and out not in outputs:
            return
        bottom = 1 / sum(1 / v for v, _ in lower if v) if all(v for v, _ in lower) else 0
        if not bottom:
            return
        floating = floats_on_output(part)
        gain = 1 + (bottom / top if floating else top / bottom) if top else 0
        if not gain:
            return
        names = "/".join(top_refs + [r for _, refs in lower for r in refs])
        wanted = net_voltage(out)
        if vref is None:
            if not fixed:
                self.add(
                    "divider",
                    "note",
                    pin,
                    f"the reference voltage of {part.value or part.symbol} is not in the table, "
                    f"so the output set by {names} was not checked (it is Vref x "
                    f"{_num(gain)}).",
                    f'take Vref from the datasheet and pass vref {{"{part.ref}": <volts>}}.',
                )
            return
        volts = vref * gain
        if wanted is None:
            self.facts.append(
                f"{part.ref}: {names} with Vref {_num(vref)} V give {_volts(volts)} on {_net(out)}"
            )
        elif abs(abs(wanted) - volts) > 0.05 * abs(wanted):
            step = abs(wanted) / vref - 1
            if step <= 0:
                advice = f"the output cannot go below {_num(vref)} V; check the part and Vref."
            elif floating:
                advice = (
                    f"lower resistor = upper x (Vout/Vref - 1) = {_num(top)} x {_num(step)} = "
                    f"{_num(top * step)} ohm."
                )
            else:
                advice = (
                    f"upper resistor = lower x (Vout/Vref - 1) = {_num(bottom / 1000)}k x "
                    f"{_num(step)} = {_num(bottom * step / 1000)}k."
                )
            self.add(
                "divider",
                "error" if abs(abs(wanted) - volts) > 0.15 * abs(wanted) else "warning",
                pin,
                f"{names} with Vref {_num(vref)} V give {_volts(volts)}, but {_net(out)} says "
                f"{_volts(wanted)}.",
                advice,
                refs=top_refs,
            )
        else:
            self.facts.append(
                f"{part.ref}: {names} with Vref {_num(vref)} V give {_volts(volts)}, "
                f"{_net(out)} is right"
            )

    def bootstrap(self) -> None:
        for part in self.ics:
            switches = [p for p in part.pins if SWITCH_PIN.match(pin_key(p))]
            if not switches or not is_regulator(part):
                continue
            for pin in part.pins:
                m = BOOT_PIN.match(pin_key(pin))
                if not m or (pin.marked and is_open(pin)):
                    continue
                same = [
                    p for p in switches if SWITCH_PIN.match(pin_key(p)).group(1) == m.group(1)  # type: ignore[union-attr]
                ]
                targets = {p.net for p in same or switches}
                near = [pin.net] + [f for _, f in far_nets(pin.net, "R")]
                if any(f in targets for n in near for _, f in far_nets(n, "C")):
                    continue
                # The resistor may also sit on the switch side.
                if any(
                    g in targets
                    for n in near
                    for _, f in far_nets(n, "C")
                    for _, g in far_nets(f, "R")
                ):
                    continue
                self.add(
                    "bootstrap",
                    "error",
                    pin,
                    f"no bootstrap capacitor between this pin and {(same or switches)[0].label}: "
                    "the high-side switch cannot turn on.",
                    "add the capacitor from the datasheet (often 100 nF) between the two pins.",
                )

    # -- enable, reset, boot -------------------------------------------------- #

    def enable_reset(self) -> None:
        for part in self.ics:
            supplies = [p.net for p in part.pins if is_supply_input(p)]
            for pin in part.pins:
                key = pin_key(pin)
                enable, reset = bool(ENABLE_PIN.match(key)), bool(RESET_PIN.match(key))
                if not enable and not reset:
                    continue
                if pin.type in ("output", "power_out", "open_collector", "no_connect"):
                    continue
                if is_open(pin):
                    self._open_control(part, pin, reset)
                elif enable and not is_low_active(pin):
                    self._enable_on_supply(part, pin, supplies)
                if is_esp(part) and (reset or key in ("EN", "CHIP_PU", "CHIP_EN")):
                    self._esp_reset(pin)

    def _open_control(self, part: Part, pin: Pin, reset: bool) -> None:
        known = _has_pull(part, pin)
        if known and (pin.marked or reset):
            return
        if is_esp(part):
            self.add(
                "open_control",
                "error" if not pin.marked else "warning",
                pin,
                "the chip enable pin is open and has no internal pull-up, so the module does not "
                "start reliably.",
                "add 10k from this pin to 3.3 V and 1 uF from this pin to ground.",
            )
            return
        what = "the reset" if reset else "the enable"
        flash = bool(re.search(r"flash", part.description, re.I))
        if known or flash or pin.marked or pin.type != "input":
            self.add(
                "open_control",
                "note",
                pin,
                f"{what} pin is open"
                + (
                    " (this part has an internal pull)."
                    if known
                    else "; right only if the part " "has an internal pull."
                ),
                "check it in the datasheet" + ("." if pin.marked else ", then mark it no-connect."),
            )
            return
        self.add(
            "open_control",
            "warning",
            pin,
            f"{what} pin is open; without an internal pull its level is random.",
            "tie it to its on-level with a pull resistor, or mark it no-connect if the datasheet "
            "names an internal pull.",
        )

    def _enable_on_supply(self, part: Part, pin: Pin, supplies: List[Net]) -> None:
        net = pin.net
        if is_ground(net) or not (net in supplies or is_supply(net)):
            return
        if not is_regulator(part) and (net in supplies or (net_voltage(net) or 99) <= 5.5):
            return
        volts = net_voltage(net)
        self.add(
            "enable_on_supply",
            "note",
            pin,
            f"the enable pin is tied directly to the supply ({_net(net)}"
            + (f", {_volts(volts)}" if volts is not None else "")
            + "); some parts allow less on this pin than on VIN.",
            "check the pin's maximum voltage in the datasheet; if it is lower, use a divider or "
            "leave the pin as the datasheet shows.",
        )

    def _esp_reset(self, pin: Pin) -> None:
        net = pin.net
        if is_open(pin) or is_supply(net):
            return
        pulled = any(is_supply(f) for _, f in far_nets(net, "R"))
        driven = any(
            kind(p.part) in ("IC", "Q", "FET") and p.part is not pin.part for p in net.pins
        )
        if not pulled and not driven:
            self.add(
                "reset_pull",
                "warning",
                pin,
                "no pull-up resistor; the pin has no internal one.",
                "add 10k from this pin to 3.3 V.",
            )
        if pulled and not any(is_ground(f) for _, f in far_nets(net, "C")):
            self.add(
                "reset_capacitor",
                "note",
                pin,
                "it has a pull-up but no capacitor to ground, so the module may start before "
                "3.3 V is stable.",
                "add 1 uF from this pin to ground.",
            )

    def boot_strap(self) -> None:
        for part in self.ics:
            if not is_esp(part):
                continue
            name = f"{part.symbol} {part.value}".upper()
            number_ = "9" if re.search(r"ESP32-?(?:C3|C6|H2)", name) else "0"
            if re.search(r"ESP32-?(?:C5|C61|P4)", name):
                continue
            pins = [
                p
                for p in part.pins
                if re.match(rf"^(?:GP)?IO{number_}(?:$|[/_])", pin_key(p).replace("GPIO", "IO"))
            ]
            for pin in pins[:1]:
                near = [
                    p
                    for n in [pin.net]
                    + [
                        f
                        for _, f in far_nets(pin.net, "R")
                        if not is_supply(f) and not is_ground(f)
                    ]
                    for p in n.pins
                ]
                if any(kind(p.part) not in ("R", "C") and p.part is not part for p in near):
                    continue
                self.add(
                    "boot_pin",
                    "note",
                    pin,
                    "nothing can pull this boot pin low, so download mode cannot be forced when "
                    "flashing fails.",
                    "add a push button or a test pad from this pin to ground.",
                )

    # -- USB ------------------------------------------------------------------ #

    def usb_c(self) -> None:
        for part in self.parts:
            if not re.search(r"USB_?C_Receptacle|USB_C.*Recept", part.symbol, re.I):
                continue
            by_key: Dict[str, List[Pin]] = defaultdict(list)
            for pin in part.pins:
                by_key[pin_key(pin)].append(pin)
            self._cc(part, by_key)
            for key in ("VBUS", "GND"):
                pins = by_key.get(key, [])
                used = [p for p in pins if not is_open(p)]
                loose = [p for p in pins if is_open(p)]
                nets = {p.net for p in used}
                if (loose and used) or len(nets) > 1:
                    self.add(
                        "usb_c_power",
                        "error",
                        _pins(loose or pins),
                        f"the {key} pins of the connector are not all joined.",
                        f"connect every {key} pin to the same net.",
                        sheet=part.sheet,
                        refs=(part.ref,),
                    )
            for key in ("D+", "D-"):
                pins = by_key.get(key, [])
                used = [p for p in pins if not is_open(p)]
                if used and (len(used) < len(pins) or len({p.net for p in used}) > 1):
                    self.add(
                        "usb_c_data",
                        "error",
                        _pins(pins),
                        f"the {key} pins are not joined, so USB works with the plug in one "
                        "direction only.",
                        f"connect {' and '.join(p.num for p in pins)} of {part.ref} together.",
                        sheet=part.sheet,
                        refs=(part.ref,),
                    )

    def _cc(self, part: Part, by_key: Dict[str, List[Pin]]) -> None:
        pins = [by_key[k][0] for k in ("CC1", "CC2") if by_key.get(k)]
        if len(pins) != 2:
            return
        if pins[0].net is pins[1].net:
            self.add(
                "usb_c_cc",
                "error",
                _pins(pins),
                "CC1 and CC2 are joined; with an e-marked cable the source then gives no VBUS.",
                "give each CC pin its own 5.1k resistor to ground.",
                sheet=part.sheet,
                refs=(part.ref,),
            )
            return
        for pin in pins:
            others_ = [p for p in pin.net.pins if p.part is not part]
            if any(kind(p.part) not in ("R", "C", "TVS", "D", "ESD", "TP") for p in others_):
                continue
            ends = [(r, f) for r, f in far_nets(pin.net, "R")]
            down = [r for r, f in ends if is_ground(f)]
            if not down:
                if ends:
                    continue  # pull-up of a source, or a part this rule does not know
                self.add(
                    "usb_c_cc",
                    "error",
                    pin,
                    "no 5.1k resistor to ground: a USB-C source gives no VBUS.",
                    "add its own 5.1k from this pin to ground.",
                )
                continue
            value = number(down[0].value)
            if value is not None and not 4500 <= value <= 5700:
                self.add(
                    "usb_c_cc",
                    "error",
                    pin,
                    f"{down[0].ref} is {down[0].value}; a sink needs 5.1k.",
                    f"change {down[0].ref} to 5.1k.",
                    refs=(down[0].ref,),
                )

    def usb_esd(self) -> None:
        for part in self.parts:
            if kind(part) != "CONN" or not re.search(r"USB", part.lib_id + part.value, re.I):
                continue
            data = [p for p in part.pins if pin_key(p) in ("D+", "D-", "DP", "DM", "DP1", "DN1")]
            used = [p for p in data if not is_open(p) and len(p.net.pins) > 1]
            if not used:
                continue
            bare = []
            for pin in used:
                near = [pin.net] + [f for _, f in far_nets(pin.net, "R", "FB", "L")]
                near += [
                    q.net
                    for p in pin.net.pins
                    if kind(p.part) in ("L", "FB", "T", "other") and len(p.part.pins) > 2
                    for q in p.part.pins
                ]
                if not any(kind(p.part) in ("ESD", "TVS", "D") for n in near for p in n.pins):
                    bare.append(pin)
            if bare:
                self.add(
                    "usb_esd",
                    "note",
                    _pins(bare),
                    "no ESD protection part on the USB data lines.",
                    "add one (for example USBLC6-2SC6) at the connector.",
                    sheet=part.sheet,
                    refs=(part.ref,),
                )

    # -- small circuits --------------------------------------------------------- #

    def i2c(self) -> None:
        for net in self.circuit.nets:
            texts = [clean_name(n).upper() for n in net.names]
            by_label = any(_I2C.search(t) for t in texts)
            named = [
                p
                for p in net.pins
                if _I2C.search(pin_key(p)) and not re.search(r"SD[IO]|MOSI|MISO", pin_key(p))
            ]
            chips = {p.part for p in net.pins if kind(p.part) in ("IC", "CONN", "BOARD", "LED_IC")}
            if not (by_label or len({p.part for p in named}) > 1) or len(chips) < 2:
                continue
            if not any(kind(p) == "IC" for p in chips):
                continue
            near = [net] + [
                f
                for r, f in far_nets(net, "R")
                if (number(r.value) or 0) < 1000 and not is_supply(f) and not is_ground(f)
            ]
            ups = [f for n in near for _, f in far_nets(n, "R")]
            ups += [f for n in near for _, f in pack_far(n)]
            if any(is_supply(f) or f.flagged or self._power_net(f) for f in ups):
                continue
            leaves = any(kind(p) in ("CONN", "BOARD") for p in chips)
            shown = named or [p for p in net.pins if p.part in chips]
            self.add(
                "i2c_pullup",
                "note" if leaves else "warning",
                _pins(shown),
                f"no pull-up resistor on the I2C line {clean_name(net.short)}"
                + (
                    "; it leaves through a connector, so it may be on the other board."
                    if leaves
                    else "."
                ),
                "add one resistor (2.2k to 10k, often 4.7k) from this line to the I/O supply.",
                sheet=shown[0].part.sheet,
                refs=[p.part.ref for p in shown],
            )

    def _power_net(self, net: Net) -> bool:
        return any(p.type in ("power_in", "power_out") for p in net.pins)

    def led(self) -> None:
        for part in self.parts:
            if kind(part) != "LED" or len(part.pins) != 2:
                continue
            sides = [self._led_side(part, p.net) for p in part.pins]
            if any(s == "limited" or s == "unknown" for s in sides):
                continue
            direct = set(sides) == {"supply", "ground"}
            if not direct and "pin" not in sides:
                continue
            self.add(
                "led_resistor",
                "error" if direct else "warning",
                part,
                (
                    "the LED is directly between supply and ground"
                    if direct
                    else "the LED is driven by a chip pin"
                )
                + " without a series resistor.",
                "put a resistor in series: R = (supply - LED forward voltage) / current, about "
                "1k for an indicator at 3.3 V.",
            )

    def _led_side(self, led: Part, net: Net) -> str:
        if is_ground(net):
            return "ground"
        if is_supply(net):
            return "supply"
        pins = [p for p in net.pins if p.part is not led]
        kinds = {kind(p.part) for p in pins}
        if "R" in kinds or "RPACK" in kinds:
            return "limited"
        if kinds == {"IC"} and all(
            p.type in ("output", "bidirectional", "tri_state") for p in pins
        ):
            text = " ".join(f"{p.part.lib_id} {p.part.description} {p.name}" for p in pins)
            if not re.search(r"LED|driver|charg|current", text, re.I):
                return "pin"
        return "unknown"

    def crystal(self) -> None:
        for part in self.parts:
            if kind(part) != "XTAL":
                continue
            pins = [
                p
                for p in part.pins
                if not is_ground(p.net)
                and not is_open(p)
                and pin_key(p) not in ("GND", "CASE", "SHIELD")
            ]
            if len(pins) != 2 or "resonator" in f"{part.symbol} {part.description}".lower():
                continue
            if pins[0].net is pins[1].net:
                continue
            bare = [p for p in pins if not self._loaded(p.net)]
            if not bare:
                continue
            chips = {
                q.part
                for p in pins
                for n in [p.net] + [f for _, f in far_nets(p.net, "R")]
                for q in n.pins
                if kind(q.part) == "IC"
            }
            if not chips:
                continue
            text = " ".join(f"{c.symbol} {c.value} {c.description}" for c in chips)
            if _INTERNAL_LOAD.search(text):
                continue
            self.add(
                "crystal_load",
                "warning" if _NEEDS_LOAD.search(text) else "note",
                part,
                f"no load capacitor to ground on {_pins(bare)}.",
                "add one from each crystal pin to ground: C = 2 x (CL - about 4 pF), CL from the "
                "crystal's datasheet. Skip this if the chip's datasheet names internal ones.",
            )

    def _loaded(self, net: Net) -> bool:
        near = [net] + [f for _, f in far_nets(net, "R")]
        return any(True for n in near for _ in far_nets(n, "C"))

    def coil_diode(self) -> None:
        for part in self.parts:
            if kind(part) not in ("RELAY", "MOTOR"):
                continue
            coil = [p for p in part.pins if re.match(r"^(?:A1|A2|\+|-|M\+|M-)$", p.num)]
            if len(coil) != 2:
                coil = [p for p in part.pins if pin_key(p) in ("A1", "A2", "+", "-")]
            if len(coil) != 2 or coil[0].net is coil[1].net:
                continue
            a, b = coil[0].net, coil[1].net
            driven = [
                n
                for n in (a, b)
                if any(kind(p.part) in ("Q", "FET") and _is_switch_end(p) for p in n.pins)
            ]
            if not driven:
                continue
            clamps = [p.part for n in (a, b) for p in n.pins if kind(p.part) in ("D", "TVS", "ESD")]
            if not clamps:
                self.add(
                    "coil_diode",
                    "warning",
                    part,
                    "a coil switched by a transistor without a flyback diode; the voltage spike "
                    "at switch-off destroys the transistor.",
                    "add a diode across the coil, cathode to the supply side.",
                )
                continue
            low = driven[0]
            high = b if low is a else a
            for diode in clamps:
                ends = {pin_key(p) or p.num: p.net for p in diode.pins}
                if kind(diode) == "D" and ends.get("K") is low and ends.get("A") is high:
                    if is_supply(high):
                        self.add(
                            "coil_diode",
                            "error",
                            diode,
                            f"the flyback diode of {part.ref} is reversed and shorts the supply "
                            "when the transistor turns on.",
                            "turn it: cathode (K) to the supply side, anode (A) to the transistor.",
                        )

    def gate(self) -> None:
        for part in self.parts:
            if kind(part) != "FET":
                continue
            for pin in part.pins:
                if pin_key(pin) not in ("G", "GATE", "G1", "G2"):
                    continue
                nets = [pin.net] + [
                    f for r, f in far_nets(pin.net, "R") if not is_ground(f) and not is_supply(f)
                ]
                reached = [p for n in nets for p in n.pins if p.part is not part]
                kinds = {kind(p.part) for p in reached}
                held = any(
                    is_ground(f) or is_supply(f) or any(q.part is part for q in f.pins)
                    for n in nets
                    for _, f in far_nets(n, "R", "RPACK")
                )
                if is_open(pin) and pin.marked:
                    continue
                if not (kinds - {"C", "R", "FET"}) and not held:
                    named = any(n.named for n in nets)
                    if is_ground(pin.net) or is_supply(pin.net):
                        continue
                    if kinds & {"FET"} or (kinds & {"R"} and len(nets) == 1):
                        continue
                    self.add(
                        "gate_floats",
                        "error" if not named else "warning",
                        pin,
                        "nothing drives this gate and no resistor holds it.",
                        "connect it to its driver and add 100k from gate to source.",
                    )
                    continue
                chips = [p for p in reached if kind(p.part) == "IC"]
                gpio = [p for p in chips if p.type in ("bidirectional", "tri_state")]
                if gpio and not held and len(chips) == len(gpio) and kinds <= {"IC", "R", "C"}:
                    self.add(
                        "gate_floats",
                        "note",
                        pin,
                        f"only {gpio[0].label} holds this gate; while the chip resets or starts "
                        "the gate floats.",
                        "add 100k from gate to source.",
                    )

    # -- shorts and polarity ------------------------------------------------------ #

    def polarity(self) -> None:
        for part in self.parts:
            if kind(part) != "C" or len(part.pins) != 2:
                continue
            if not re.search(r"polari|^CP", f"{part.symbol} {part.description}", re.I):
                continue
            if re.search(
                r"unpolari|non.?polari|bipolar", f"{part.symbol} {part.description}", re.I
            ):
                continue
            plus = next((p for p in part.pins if p.num == "1" or pin_key(p) == "+"), None)
            if plus is None:
                continue
            far = others(part, plus)[0].net
            if not is_ground(plus.net) or is_ground(far) or is_negative(far):
                continue
            if not is_supply(far):
                continue
            self.add(
                "polarity",
                "error",
                plus,
                f"the plus pin of this polarised capacitor is on ground and its minus pin on "
                f"{_net(far)}.",
                f"turn {part.ref} round so that pin 1 (+) is on the positive side.",
            )

    def joined_supplies(self) -> None:
        for net in self.circuit.nets:
            places: Dict[str, str] = {}
            for s in net.symbols:
                if not s.is_flag:
                    places.setdefault(clean_name(s.name), f"{s.sheet} {_spot(s.at)}")
            for x in net.labels:
                if x.kind != "directive_label" and voltage_of(x.text) is not None:
                    if re.fullmatch(r"[+-]?[\dV.]+", clean_name(x.text), re.I):
                        places.setdefault(clean_name(x.text), f"{x.sheet} {_spot(x.at)}")
            grounds = [n for n in places if is_ground(Net(n))]
            volts = {n: voltage_of(n) for n in places if n not in grounds}
            known = {n: v for n, v in volts.items() if v is not None}
            clash = [
                (a, b) for a, b in combinations(sorted(known), 2) if abs(known[a] - known[b]) > 0.05
            ]
            if grounds and volts:
                clash.insert(0, (sorted(volts)[0], grounds[0]))
            for a, b in clash[:1]:
                ground = b in grounds
                self.add(
                    "joined_supplies",
                    "error",
                    f"{a} and {b}",
                    f"{'a supply and ground are' if ground else 'two different supplies are'} "
                    f"wired together ({a} at sheet {places[a]}, {b} at sheet {places[b]}).",
                    "delete the wire that joins them. Every pin of both is on one net now.",
                    refs=(a, b),
                )

    def shorted_outputs(self) -> None:
        for net in self.circuit.nets:
            pins = [
                p
                for p in net.pins
                if p.type in ("output", "power_out") and kind(p.part) in ("IC", "OSC")
            ]
            by_part: Dict[Part, Pin] = {}
            for p in pins:
                by_part.setdefault(p.part, p)
            if len(by_part) < 2:
                continue
            if len({p.lib_id for p in by_part}) == 1:
                continue  # paralleled on purpose
            self.add(
                "shorted_outputs",
                "error",
                _pins(by_part.values()),
                f"outputs of different parts are joined on {_net(net)}; they work against each "
                "other.",
                "separate them, or put a diode, switch or resistor between them.",
                sheet=next(iter(by_part)).sheet,
                refs=[p.ref for p in by_part],
            )

    # -- names and leftovers -------------------------------------------------------- #

    def similar_names(self) -> None:
        groups: Dict[str, Dict[Net, str]] = defaultdict(dict)
        for net in self.circuit.nets:
            for name in net.names:
                groups[_canonical(name)].setdefault(net, name)
        for nets in groups.values():
            for (a, name_a), (b, name_b) in combinations(nets.items(), 2):
                self._similar(a, name_a, b, name_b)

    def _similar(self, a: Net, name_a: str, b: Net, name_b: str) -> None:
        def place(net: Net, name: str) -> Tuple[str, str, bool, str]:
            for s in net.symbols:
                if s.name == name and not s.is_flag:
                    return "power symbol", s.sheet, True, ""
            for x in net.labels:
                if x.text == name:
                    return x.kind.replace("_", " "), x.sheet, x.kind == "global_label", x.sheet
            return "name", "", True, ""

        if name_a == name_b and any(
            x.kind == "hierarchical_label" and x.text == name_a for n in (a, b) for x in n.labels
        ):
            return
        kind_a, sheet_a, global_a, _ = place(a, name_a)
        kind_b, sheet_b, global_b, _ = place(b, name_b)
        text_a, text_b = clean_name(name_a), clean_name(name_b)
        volts = _canonical(name_a).endswith(" V")
        if name_a == name_b:
            if not (volts or global_a or global_b):
                # The same local name on two sheets is normal; it is a mistake when one of
                # them leads nowhere.
                if sheet_a == sheet_b or min(len(a.pins), len(b.pins)) > 1:
                    return
                if self._sheet_file(sheet_a) == self._sheet_file(sheet_b):
                    return
            what = (
                f"{kind_a} {text_a} on sheet {sheet_a} and {kind_b} {text_b} on sheet {sheet_b} "
                "are two separate nets; a local label joins only within its own sheet."
            )
            todo = "use the same global label or power symbol in both places."
        else:
            if not volts and min(len(a.pins), len(b.pins)) > 1:
                return
            what = (
                f"{kind_a} {text_a} (sheet {sheet_a}) and {kind_b} {text_b} (sheet {sheet_b}) "
                "look like the same net but are not connected."
            )
            todo = f"use one spelling, for example {text_a} everywhere (rename_schematic_net)."
        self.add(
            "similar_names", "warning", f"{text_a} / {text_b}", what, todo, refs=(name_a, name_b)
        )

    def _sheet_file(self, sheet: str) -> str:
        return next((p.file for p in self.circuit.parts if p.sheet == sheet), sheet)

    def stray_marks(self) -> None:
        by_sheet: Dict[Tuple[str, str], List[str]] = defaultdict(list)
        for mark in self.circuit.stray_marks:
            by_sheet[(mark.sheet, mark.file)].append(_spot(mark.at))
        for (sheet, file), spots in by_sheet.items():
            many = len(spots) > 1
            self.add(
                "stray_no_connect",
                "warning",
                ", ".join(spots),
                f"{'these no-connect marks sit' if many else 'this no-connect mark sits'} on no "
                "pin; left over from a part that was deleted or moved (not a KiCad quirk).",
                f"delete_no_connect with schematicPath {file} and position "
                f"[{spots[0][1:-1]}]" + (", then the others." if many else "."),
                sheet=sheet,
            )

    def lonely_nets(self) -> None:
        lonely = []
        for net in self.circuit.nets:
            texts = [x for x in net.labels if x.kind != "directive_label"]
            if not texts or any(not s.is_flag for s in net.symbols):
                continue
            pins = [p for p in net.pins if kind(p.part) != "TP"]
            if len(pins) > 1 or len(net.pins) > 1 or any(p.marked for p in pins):
                continue
            end = pins[0].label if pins else "no pin"
            lonely.append((texts[0], f"{clean_name(texts[0].text)} ({end})", net))
        # A header with every pin named is a pinout, for example in a template.
        header = [t for t in lonely if t[2].pins and kind(t[2].pins[0].part) == "CONN"]
        if len(header) > 10 or not self.ics:
            lonely = [t for t in lonely if t not in header]
        if lonely:
            self.add(
                "one_pin_net",
                "note",
                _list([t for _, t, _ in lonely]),
                "a named net that reaches only one pin or none.",
                "connect the other end, correct the spelling, or delete the label.",
                sheet=lonely[0][0].sheet if len({x.sheet for x, _, _ in lonely}) == 1 else "",
                refs=[x.text for x, _, _ in lonely],
            )

    def fields(self) -> None:
        real = [
            p
            for p in self.circuit.parts
            if p.on_board
            and not p.simulated
            and not p.dnp
            and kind(p) not in ("SIM", "MECH", "TP", "BOARD")
            and not p.ref.startswith("#")
        ]
        bare = [p for p in real if not p.footprint.strip() and p.in_bom]
        if bare:
            self.add(
                "no_footprint",
                "note",
                _list(p.ref for p in bare),
                f"{len(bare)} part{'s have' if len(bare) > 1 else ' has'} no footprint.",
                "assign one before the board is made.",
                sheet=bare[0].sheet if len({p.sheet for p in bare}) == 1 else "",
                refs=[p.ref for p in bare],
            )
        blank = [
            p
            for p in real
            if p.value.strip() in ("", "~")
            or (kind(p) in ("R", "C", "L") and p.value.strip() == p.symbol)
        ]
        if blank:
            self.add(
                "no_value",
                "note",
                _list(p.ref for p in blank),
                f"{len(blank)} part{'s have' if len(blank) > 1 else ' has'} no value.",
                "set the value.",
                sheet=blank[0].sheet if len({p.sheet for p in blank}) == 1 else "",
                refs=[p.ref for p in blank],
            )

    def references(self) -> None:
        for ref, parts in self.circuit.duplicates.items():
            self.add(
                "duplicate_reference",
                "error",
                ref,
                f"{len(parts)} parts have this reference: "
                + ", ".join(f"{p.value} at {p.sheet} {_spot(p.at)}" for p in parts)
                + ".",
                "give each its own number (annotate_schematic).",
                sheet=parts[0].sheet,
                refs=(ref,),
            )
        blank = [p for p in self.circuit.parts if p.ref.endswith("?")]
        if blank:
            self.add(
                "no_reference",
                "warning",
                _list({f"{p.ref} {p.value}" for p in blank}),
                f"{len(blank)} part{'s have' if len(blank) > 1 else ' has'} no number yet.",
                "run annotate_schematic.",
                refs=[p.ref for p in blank],
            )


RULES = (
    "supply_source",
    "supply_on_ground",
    "shorted_part",
    "decoupling",
    "converter_caps",
    "feedback",
    "bootstrap",
    "enable_reset",
    "boot_strap",
    "usb_c",
    "usb_esd",
    "i2c",
    "led",
    "crystal",
    "coil_diode",
    "gate",
    "polarity",
    "joined_supplies",
    "shorted_outputs",
    "similar_names",
    "stray_marks",
    "lonely_nets",
    "fields",
    "references",
)

_I2C = re.compile(r"(?:^|[^A-Z])(?:I2C\d*[_-]?)?(?:SDA|SCL)\d*(?:$|[^A-Z])")
_INTERNAL_LOAD = re.compile(
    r"nRF54|EFM32|EFR32|EFM8|DS1307|DS323\d|DS13\d\d|PCF85\d\d|MCP794\d\d|RV-?\d{4}|BQ32|M41T|"
    r"CH32|CH5\d\d|CY7C|FX2|FT2232|SI53|SI5351|CP21\d\d|ISL12",
    re.I,
)
#: Chips known to need load capacitors at their crystal.
_NEEDS_LOAD = re.compile(
    r"STM32|STM8|ATmega|ATtiny|ATxmega|RP2040|RP2350|\bPIC\d|ESP32|ESP8266|CH340|W5[15]00|"
    r"LAN87\d\d|ENC28J60|MCP2515|SJA1000|nRF5[123]",
    re.I,
)
#: Parts whose enable or reset pin has a pull inside, by symbol or value.
_PULLS = re.compile(
    r"^(?:STM32|STM8|GD32|ATTINY|ATMEGA|ATXMEGA|ATSAM|AT89|PIC|NRF5|RP20|RP23|MIMX|LPC|EFM|EFR|"
    r"TPS54|TPS5420|TPS5430|TPS5431|TPS5450|LMR1|LM284|MP1470|MP1584|CH32|CH34|CP21|FT2|LT112[19]|FE1|GL85|USB2)",
    re.I,
)


def _has_pull(part: Part, pin: Pin) -> bool:
    return bool(_PULLS.match(part.symbol) or _PULLS.match(part.value))


def _is_switch_end(pin: Pin) -> bool:
    return pin_key(pin) in ("D", "C", "S", "E", "D1", "D2", "C1", "C2")


def _canonical(name: str) -> str:
    """Names a reader takes for one net get the same key."""
    text = clean_name(name).strip()
    if re.fullmatch(r"\+?\d+(?:\.\d+)?V\d*", text, re.I):
        volts = voltage_of(text.upper())
        if volts is not None:
            return f"{volts:g} V"
    text = re.sub(r"^\+(?=\d|V)", "", text.upper())
    return re.sub(r"(?<=\w)[ _\-./]+(?=\w)|(?<=[A-Z])_(?=\d)", "", text)


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #


def _count(number_: int, word: str) -> str:
    return f"{number_} {word}{'' if number_ == 1 else 's'}"


def _ignored(finding: Finding, ignore: Sequence[str]) -> bool:
    for entry in ignore:
        rule, _, ref = str(entry).partition(":")
        if rule.strip() not in (finding.rule, "*"):
            continue
        wanted = ref.strip()
        if not wanted or wanted in finding.refs:
            return True
        if re.search(rf"(?<![\w.]){re.escape(wanted)}(?![\w])", finding.where):
            return True
    return False


def lint(
    circuit: Circuit, vref: Optional[Dict[str, float]] = None, ignore: Sequence[str] = ()
) -> Dict[str, Any]:
    linter = Linter(circuit, vref)
    found = linter.run()
    kept = [f for f in found if not _ignored(f, ignore)]
    counts = {s: sum(f.severity == s for f in kept) for s in SEVERITIES}
    size = (
        f"{_count(len(circuit.parts), 'part')}, {_count(len(circuit.nets), 'net')}, "
        f"{_count(len(circuit.sheets), 'sheet')}"
    )
    if counts["error"] or counts["warning"]:
        head = ", ".join(_count(counts[s], s) for s in SEVERITIES)
    elif counts["note"]:
        head = f"No errors or warnings, {_count(counts['note'], 'note')}"
    else:
        head = "No findings"
    lines = [f"{head} ({size})"]
    if circuit.unlinked:
        lines.append("This sheet belongs to no project root, so only this file was read.")
    lines += [f.line() for f in kept]
    lines += [f"ok {fact}" for fact in linter.facts]
    if len(found) > len(kept):
        lines.append(f"{len(found) - len(kept)} more hidden by ignore")
    return {
        "success": True,
        "message": lines[0],
        "report": "\n".join(lines),
        "counts": counts,
        "ignored": len(found) - len(kept),
        "findings": [
            {
                "rule": f.rule,
                "severity": f.severity,
                "where": f.where,
                "sheet": f.sheet,
                "what": f.what,
                "fix": f.todo,
            }
            for f in kept
        ],
    }


def explain_undriven(circuit: Circuit, ref: str, num: str) -> Tuple[str, str]:
    """Cause and fix of ERC's power_pin_not_driven for one pin, or two empty strings."""
    pin = next(
        (p for part in circuit.parts if part.ref == ref for p in part.pins if p.num == num), None
    )
    net = pin.net if pin else None
    if net is None:
        net = next((n for n in circuit.nets if any(s.ref == ref for s in n.symbols)), None)
    if net is None:
        return "", ""
    name = _net(net)
    if is_ground(net):
        return (
            f"{name} has no power output pin; ERC wants to know where ground comes from.",
            "Add one PWR_FLAG on this net (one for the whole project).",
        )
    found, reach = Linter(circuit)._source(net)
    if not found:
        return (
            f"Nothing feeds {name}: no regulator output, connector, inductor, diode or switch is "
            "on it. A capacitor is not a supply.",
            "Wire it to its source. Do not add a PWR_FLAG here; that only hides the fault.",
        )
    feeders = {
        p.part.ref for n in reach for p in n.pins if kind(p.part) not in ("C", "R", "IC", "TP")
    }
    through = f" (through {_list(feeders, 4)})" if feeders else ""
    return (
        f"{name} is supplied from outside{through}, but no pin on it is typed as a power output.",
        "Add one PWR_FLAG on this net.",
    )


def lint_circuit(
    params: Dict[str, Any], load: Callable[[Path], Circuit] = load_circuit
) -> Dict[str, Any]:
    path = params.get("schematicPath")
    if not path:
        return {
            "success": False,
            "message": "schematicPath is missing: give the absolute path of a .kicad_sch file.",
        }
    vref, ignore = params.get("vref") or {}, params.get("ignore") or []
    if not isinstance(vref, dict) or not all(
        isinstance(v, (int, float)) and v > 0 for v in vref.values()
    ):
        return {
            "success": False,
            "message": 'vref maps a reference to volts, for example {"U2": 0.596}.',
        }
    if isinstance(ignore, str):
        ignore = [ignore]
    names = RULE_NAMES | {"*"}
    unknown = [str(e) for e in ignore if str(e).partition(":")[0].strip() not in names]
    if unknown:
        return {
            "success": False,
            "message": f"ignore: unknown rule {', '.join(unknown)}. Write \"rule:REF\" or "
            f"\"rule\", for example \"usb_esd:J1\". Rules: {', '.join(sorted(RULE_NAMES))}",
        }
    try:
        circuit = load(Path(path))
    except CircuitError as exc:
        return {"success": False, "message": str(exc)}
    refs = {p.ref for p in circuit.parts}
    missing = [r for r in vref if r not in refs]
    if missing:
        return {"success": False, "message": f"vref: no part {', '.join(missing)} in this design."}
    return lint(circuit, vref, ignore)


RULE_NAMES = {
    *("supply_source", "supply_on_ground", "shorted_part", "decoupling", "converter_caps"),
    *("feedback", "divider", "bootstrap", "open_control", "enable_on_supply", "reset_pull"),
    *("reset_capacitor", "boot_pin", "usb_c_power", "usb_c_data", "usb_c_cc", "usb_esd"),
    *("i2c_pullup", "led_resistor", "crystal_load", "coil_diode", "gate_floats", "polarity"),
    *("joined_supplies", "shorted_outputs", "similar_names", "stray_no_connect", "one_pin_net"),
    *("no_footprint", "no_value", "duplicate_reference", "no_reference"),
}
