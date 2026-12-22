"""What kind of part, pin and net something is, read from names, types and libraries.

Used by the circuit lint. Every function answers "don't know" (None, "" or
"other") rather than guess, because a wrong guess becomes a false finding.
"""

from __future__ import annotations

import re
from typing import Iterator, List, Optional, Tuple

from commands.circuit_model import Net, Part, Pin, clean_name

# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #

_NUMBER = re.compile(
    r"^\s*(\d+(?:[.,]\d+)?)\s*([pnuµμmkKMGR]?)(\d*)\s*(?:Ω|ohms?|[Rr]|[FfHh])?(?=$|[\s/,;_%±(])"
)
_SCALE = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3}
_SCALE.update({"": 1.0, "R": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9})


def number(text: str) -> Optional[float]:
    """``"5.1k"``, ``"5k1"``, ``"100nF/16V"``, ``"0R"`` -> a number in base units."""
    m = _NUMBER.match(text or "")
    if not m:
        return None
    whole, unit, rest = m.groups()
    if rest and (not unit or "." in whole or "," in whole):
        return None
    return float(whole.replace(",", ".") + ("." + rest if rest else "")) * _SCALE[unit]


_VOLTS = re.compile(r"(?<![A-Za-z0-9.])([+-]?)(\d+)[Vv](\d+)(?![0-9])")
_VOLTS_POINT = re.compile(r"(?<![A-Za-z0-9.])([+-]?)(\d+(?:[.]\d+)?)[Vv](?![0-9])(?![A-Za-z])")


def voltage_of(name: str) -> Optional[float]:
    """The voltage a net or pin name states: ``+3V3``, ``VDD_1.8V``, ``-12V``."""
    text = clean_name(name).replace("_", " ")
    m = _VOLTS.search(text)
    if m:
        value = float(f"{m.group(2)}.{m.group(3)}")
    else:
        m = _VOLTS_POINT.search(text)
        if not m:
            return None
        value = float(m.group(2))
    return -value if m.group(1) == "-" else value


# --------------------------------------------------------------------------- #
# Nets
# --------------------------------------------------------------------------- #

_GROUND = re.compile(
    r"^(?:[A-Z]{0,8}[_-]?GND(?:[A-Z]{0,8}|[_-][A-Z0-9]+|\d)?|GNDREF|0V|VSS[A-Z]?|EARTH\w*|CHASSIS|"
    r"PE|[A-Z]*GROUND)$",
    re.I,
)
_SUPPLY = re.compile(
    r"^(?:\+.*|[+-]?\d+(?:[.]\d+)?V\d*(?:[_-]?[A-Z0-9]+)*|[ADP]?V(?:CC|DD|EE|PP|IN|OUT|BUS|BAT|SYS|"
    r"AA|REG|MOT|DRIVE)[A-Z0-9_]*|V[+-]|VBATT?|VCC\w*|[A-Z0-9]+_V(?:CC|DD|BUS|BAT|IN|OUT))$",
    re.I,
)
_NEGATIVE = re.compile(r"^(?:-.*|VEE\w*|V-|VSS|VNEG\w*|NEG\w*|.*_N(?:EG)?|.*-)$", re.I)


def is_ground(net: Net) -> bool:
    return any(_GROUND.match(clean_name(n)) for n in net.names)


#: Signals named after a supply: ``5V_EN``, ``VIN_OK``.
_ABOUT_SUPPLY = re.compile(
    r"(?:EN(?:ABLE)?|ON|OFF|PG|OK|PGOOD|GOOD|SENSE|SNS|FB|MON|DET|ADC|SEL|FAULT|FLT|INT)\d*$", re.I
)


def is_supply(net: Net) -> bool:
    if is_ground(net):
        return False
    if any(not s.is_flag for s in net.symbols):
        return True
    names = [clean_name(n) for n in net.names]
    return any(_SUPPLY.match(n) and not _ABOUT_SUPPLY.search(n) for n in names)


def is_negative(net: Net) -> bool:
    return any(_NEGATIVE.match(clean_name(n)) for n in net.names)


def net_voltage(net: Net) -> Optional[float]:
    found = {v for v in (voltage_of(n) for n in net.names) if v is not None}
    return found.pop() if len(found) == 1 else None


# --------------------------------------------------------------------------- #
# Pins
# --------------------------------------------------------------------------- #


def pin_key(pin: Pin) -> str:
    """The pin name without markup, upper case: ``~{SHDN}`` -> ``SHDN``."""
    return clean_name(pin.name).replace("~", "").strip().upper()


def is_low_active(pin: Pin) -> bool:
    return "~" in pin.name


GROUND_PIN = re.compile(
    r"^(?:[A-Z]{0,6}[_-]?GND.*|VSS\w*|VEE\w*|EP(?:AD)?\d*|(?:THERMAL|POWER)?[_ ]?PAD|TAB|COM|RTN|"
    r"V-|GROUND|0V|MGMT|PGND\w*|SHIELD\w*|NC\d*|-VIN|VIN-|DAP|E?GP|SUB)$"
)
SUPPLY_PIN = re.compile(
    r"^(?:[ADIP]?V(?:CC|DD|IN)[A-Z0-9_/]*|VI|IN|V\+|\+?V?\d+V\d*|\d+\.\d+V|VBAT\w*|VSUPPLY|VS|PVIN\w*|VM)$"
)
FEEDBACK_PIN = re.compile(r"^(?:V?FB\d?|FBX|V?ADJ|FEEDBACK|VSENSE|VSNS|SENSE/ADJ|FB/VO(?:UT)?)$")
BOOT_PIN = re.compile(r"^(?:C?BOOT|V?BST|CB|BS|BOOST|V?BOOT|BOOTSTRAP)(\d?|[AB]?)$")
SWITCH_PIN = re.compile(r"^(?:V?SW|LX|PH|PHASE|SWITCH)(\d?|[AB]?)$")
ENABLE_PIN = re.compile(
    r"^(?:EN(?:A|ABLE)?\d?|EN/.*|SHDN\d?(?:/.*)?|SHUTDOWN|CHIP_(?:PU|EN)|ON/OFF|CE|RUN)$"
)
RESET_PIN = re.compile(r"^(?:N?RE?SE?T(?:N|B|_N)?|RESET.*|NRST.*|MCLR.*|XRES|POR)$")


def is_supply_input(pin: Pin) -> bool:
    return pin.type == "power_in" and not GROUND_PIN.match(pin_key(pin))


def is_open(pin: Pin) -> bool:
    """Nothing but this pin on the net, and no name that could join it elsewhere."""
    others = [p for p in pin.net.pins if p.part is not pin.part or p.net is not pin.net]
    return not others and not pin.net.labels and not pin.net.symbols


# --------------------------------------------------------------------------- #
# Parts
# --------------------------------------------------------------------------- #

_BY_SYMBOL: List[Tuple[str, str]] = [
    # regular expression on "library:symbol", kind
    (r"^Device:(?:R|R_US|R_Small.*|R_Shunt.*|R_Potentiometer.*|R_Trim.*|RTRIM|R_Variable.*)$", "R"),
    (r"^Device:(?:R_Pack|R_Network).*", "RPACK"),
    (r"^Device:(?:Thermistor|Varistor|R_Photo|LDR).*", "R"),
    (r"^Device:C(?:_.*|P.*)?$", "C"),
    (r"^Device:(?:FerriteBead|Ferrite_Bead).*", "FB"),
    (r"^Device:L_(?:Ferrite)$", "FB"),
    (r"^Device:L(?:_.*)?$", "L"),
    (r"^Device:.*LED.*", "LED"),
    (r"^LED:.*", "LED_IC"),
    (r"^(?:Device|Diode):.*(?:TVS|Zener|SMAJ|SMBJ|SMF|SMCJ|P6KE|1\.5KE|ESD).*", "TVS"),
    (r"^(?:Device:D(?:_.*)?|Diode(?:_\w+)?:.*)$", "D"),
    (r"^Power_Protection:.*", "ESD"),
    (r"^(?:Device:(?:Crystal|Resonator).*)$", "XTAL"),
    (r"^Oscillator:.*", "OSC"),
    (r"^(?:Connector|Conn).*:.*(?:TestPoint).*", "TP"),
    (r"^(?:Connector\w*|Conn\w*):.*", "CONN"),
    (r"^Switch:.*", "SW"),
    (r"^Jumper:.*", "JP"),
    (r"^Device:(?:Fuse|Polyfuse).*", "F"),
    (r"^Device:Battery.*", "BAT"),
    (
        r"^(?:Transistor_FET\w*|Device:Q_[NP]MOS\w*|Device:Q_[NP]JFET\w*|Transistor_Power_Module):?.*",
        "FET",
    ),
    (r"^(?:Transistor_\w+|Device:Q_\w+):.*", "Q"),
    (r"^Relay(?:_\w+)?:.*", "RELAY"),
    (r"^Motor:.*", "MOTOR"),
    (r"^Mechanical:.*", "MECH"),
    (r"^Graphic.*:.*", "MECH"),
    (r"^Isolator:.*", "IC"),
    (r"^Simulation_SPICE:.*", "SIM"),
    (r"^RF_Module:.*", "IC"),
    (r"^Transformer:.*", "T"),
    (r"^Device:(?:Speaker|Buzzer|Microphone|Antenna).*", "other"),
]
_BY_PREFIX = {
    **{"R": "R", "C": "C", "L": "L", "FB": "FB", "D": "D", "LED": "LED", "J": "CONN", "P": "CONN"},
    **{"CN": "CONN", "X": "XTAL", "Y": "XTAL", "SW": "SW", "S": "SW", "JP": "JP", "SB": "JP"},
    **{"F": "F", "BT": "BAT", "Q": "Q", "TP": "TP", "K": "RELAY", "M": "MOTOR", "H": "MECH"},
    **{"RN": "RPACK", "RP": "RPACK", "U": "IC", "IC": "IC", "VR": "IC", "T": "T", "A": "BOARD"},
    **{"CON": "CONN", "NT": "JP", "MH": "MECH", "FID": "MECH", "TR": "Q", "TVS": "TVS"},
}
#: Two-pin kinds: with another pin count the prefix was misleading.
_TWO_PIN = {"R", "C", "L", "FB", "F"}


def kind(part: Part) -> str:
    cached = part.fields.get("\0kind")
    if cached is None:
        cached = part.fields["\0kind"] = _kind(part)
    return cached


def _kind(part: Part) -> str:
    count = len({p.num for p in part.pins})
    for pattern, result in _BY_SYMBOL:
        if re.match(pattern, part.lib_id):
            return result
    result = _BY_PREFIX.get(part.prefix.upper(), "other")
    text = f"{part.symbol} {part.value} {part.description}"
    if result == "D":
        if re.search(r"\bLED\b|(?:^|_)LED", text):
            return "LED" if count == 2 else "LED_IC"
        if re.search(r"TVS|ESD|zener|SMAJ|SMBJ|USBLC|PRTR|SP05", text, re.I):
            return "TVS" if count == 2 else "ESD"
    if result in ("IC", "D") and re.search(r"\bESD\b|USBLC6|TPD\dE|PRTR5V|SRV05|IP4220", text):
        return "ESD"
    if result == "Q" and any(pin_key(p) in ("G", "GATE") for p in part.pins):
        return "FET"
    if result == "XTAL" and re.search(r"oscillator|TCXO|\bXO\b", text, re.I):
        return "OSC"
    if result == "XTAL" and any(p.type in ("power_in", "output") for p in part.pins):
        return "OSC"
    if result in _TWO_PIN and count != 2:
        return "other"
    return result


def is_regulator(part: Part) -> bool:
    if part.lib.startswith("Regulator_"):
        return True
    text = f"{part.description} {part.keywords}"
    return kind(part) == "IC" and bool(
        re.search(r"regulator|(?:buck|boost|step.?(?:down|up)|dc.?dc) conv|\bLDO\b", text, re.I)
    )


def is_switcher(part: Part) -> bool:
    """A converter with its own switch node and an inductor on it."""
    if kind(part) != "IC" or not is_regulator(part):
        return False
    return any(
        kind(p.part) == "L"
        for pin in part.pins
        if SWITCH_PIN.match(pin_key(pin))
        for p in pin.net.pins
    )


def is_esp(part: Part) -> bool:
    return bool(re.search(r"ESP32|ESP8266|ESP-?12", f"{part.symbol} {part.value}", re.I))


def others(part: Part, pin: Pin) -> List[Pin]:
    """The pins of a two-net part on the far side of *pin*."""
    return [p for p in part.pins if p.num != pin.num]


def far_nets(net: Net, *kinds: str) -> Iterator[Tuple[Part, Net]]:
    """``(part, net on its other side)`` for each two-pin part of *kinds* on *net*."""
    for pin in net.pins:
        if pin.part.dnp or kind(pin.part) not in kinds:
            continue
        far = others(pin.part, pin)
        if len(far) == 1 and far[0].net is not net:
            yield pin.part, far[0].net


def pack_far(net: Net) -> Iterator[Tuple[Part, Net]]:
    """The same for resistor packs: ``R1.1``/``R1.2`` pairs or a common pin."""
    for pin in net.pins:
        if kind(pin.part) != "RPACK":
            continue
        pair = re.sub(r"\.\d+$", "", pin.name)
        for p in pin.part.pins:
            if p.net is not net and ("COMMON" in p.name.upper() or p.name.startswith(pair + ".")):
                yield pin.part, p.net


# --------------------------------------------------------------------------- #
# Reference voltages (volts at the feedback pin) of common adjustable parts
# --------------------------------------------------------------------------- #

VREF: List[Tuple[str, float]] = [
    (r"TPS54[23]02|TPS54308", 0.596),
    (r"TPS5420|TPS5430|TPS5431|TPS5450", 1.221),
    (r"TPS54331|TPS54360|TPS54340|TPS54560|TPS54233|TPS56339", 0.8),
    (r"TPS562200|TPS563200", 0.765),
    (r"TPS562201|TPS563201|TPS562208|TPS563208", 0.768),
    (r"TPS6213[0-3]|TPS6215\d|TPS6216\d", 0.8),
    (r"LM2596|LM2576|LM2575|LM259[45]", 1.23),
    (r"LM267[2-9]|LM2670", 1.21),
    (r"LM284[0-2]|LMR14206|LMR16006", 0.765),
    (r"LM2734", 0.8),
    (r"LMR33[56]\d0|LMR36510|LMR50410", 1.0),
    (r"LM317|LM338|LM350|LM337", 1.25),
    (r"(?:LM|AMS|LD|TLV|NCP|AZ|LT)1117|LM1084|LM1085|LM1086|LD1086", 1.25),
    (r"AP2112", 0.8),
    (r"AP6[23]\d{3}", 0.8),
    (r"AOZ128[0-4]", 0.8),
    (r"MP1584|MP1470", 0.8),
    (r"MP2307", 0.925),
    (r"MT3608", 0.6),
    (r"XL6009|MC3[34]063", 1.25),
    (r"MIC5205|MIC5219", 1.242),
    (r"TLV6256[89]", 0.6),
]
#: A fixed-output variant: its feedback or sense pin goes straight to the output.
_FIXED = re.compile(r"[-_ ](?:\d+(?:\.\d+)?V?|\d+V\d+)(?=$|[-_ /A-Z])|AP6[23]\d0[35]", re.I)


def reference_voltage(part: Part) -> Optional[float]:
    for text in (part.value, part.symbol):
        for pattern, volts in VREF:
            if re.search(pattern, text, re.I):
                return volts
    return None


def floats_on_output(part: Part) -> bool:
    """LM317 family: no ground pin, and the reference lies between output and ADJ.

    Vout = Vref x (1 + lower/upper) there, not Vref x (1 + upper/lower).
    """
    return part.lib == "Regulator_Linear" and not any(
        p.type != "no_connect" and GROUND_PIN.match(pin_key(p)) and not pin_key(p).startswith("NC")
        for p in part.pins
    )


def is_fixed(part: Part) -> bool:
    if re.search(
        r"adjustable|\badj\b|[-_]ADJ", f"{part.value} {part.symbol} {part.description}", re.I
    ):
        return False
    if re.search(r"\bfixed\b", part.description, re.I):
        return True
    return bool(_FIXED.search(part.symbol) or _FIXED.search(part.value))
