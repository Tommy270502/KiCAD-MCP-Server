"""Component values, ratings and packages, read the way people and catalogues write them.

``10uF``, ``10µF``, ``10u`` and ``10000nF`` are one capacitance, ``4k7`` and
``4.7k`` one resistance. The same reader is used for a search text, for the
value field of a schematic symbol and for a catalogue description such as
``10V 22uF X5R ±20% 0603 Multilayer Ceramic Capacitors MLCC - SMD/SMT ROHS``,
so both sides of a comparison are numbers.

Nothing here opens a file or a database.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9}
UNIT_OF_KIND = {"R": "Ω", "C": "F", "L": "H", "FB": "Ω", "Y": "Hz"}


@dataclass
class Spec:
    """What a text says about a part. None or "" means: not said."""

    kind: str = ""  # R C L FB Y LED D RN (array) ...
    style: str = ""  # of a capacitor: mlcc, tantalum, electrolytic, other
    value: Optional[float] = None  # ohm, farad, henry, hertz; a bead: ohm at 100 MHz
    voltage: Optional[float] = None
    current: Optional[float] = None
    power: Optional[float] = None
    tolerance: Optional[float] = None  # per cent, the wider side
    dielectric: str = ""
    package: str = ""  # one of the names package_of() returns
    dcr: Optional[float] = None
    currents: Tuple[float, ...] = ()
    codes: List[str] = field(default_factory=list)  # C-numbers
    words: List[str] = field(default_factory=list)  # what was not understood
    typed: List[str] = field(default_factory=list)  # V/A/W texts, for exact text matches


def clean(text: object) -> str:
    """One spelling for micro, ohm and full-width signs."""
    out = str(text or "")
    for old, new in (
        ("µ", "u"),
        ("μ", "u"),
        ("\u2126", "Ω"),
        ("％", "%"),
        ("，", ","),
        ("＋", "+"),
        ("+/-", "±"),
        ("+-", "±"),
    ):
        out = out.replace(old, new)
    return out


def same(a: Optional[float], b: Optional[float]) -> bool:
    return a is not None and b is not None and math.isclose(a, b, rel_tol=2e-4, abs_tol=1e-15)


def number(value: float, digits: int = 4) -> str:
    text = f"{value:.{digits}g}"
    return f"{float(text):.0f}" if "e" in text else text


def quantity(value: Optional[float], unit: str) -> str:
    """``quantity(1e-7, "F")`` -> ``100nF``, the spelling the catalogue uses."""
    if value is None:
        return "?"
    if value == 0:
        return f"0{unit}"
    names = {
        "Ω": ("m", "", "k", "M", "G"),
        "F": ("p", "n", "u", "m", ""),
        "H": ("n", "u", "m", ""),
    }.get(unit, ("u", "m", "", "k", "M", "G"))
    if unit == "F" and 1e-3 <= value < 1e-2:
        return f"{number(value / 1e-6)}uF"
    best = names[0]
    for name in names:
        if value >= PREFIX[name] * (1 - 1e-9):
            best = name
    return f"{number(value / PREFIX[best], 5)}{best}{unit}"


def spellings(value: float, unit: str) -> List[str]:
    """Every way a catalogue may write *value*: 100nF, 0.1uF, 100000pF."""
    if value == 0:
        return [f"0{unit}"]
    found = []
    names = {"Ω": "m k M G", "F": "p n u m", "H": "n u m", "Hz": "k M G"}[unit].split() + [""]
    for name in names:
        scaled = value / PREFIX[name]
        if 0.001 <= scaled < 1e6:
            text = f"{scaled:.6g}"
            if "e" not in text:
                found.append(f"{text}{name}{unit}")
    return found


# --------------------------------------------------------------------------- #
# Single quantities
# --------------------------------------------------------------------------- #

_OHM = r"(?:Ω|ohms?|OHMS?|Ohms?|R|r)"
_VALUE = re.compile(
    rf"^(?P<n>\d+(?:\.\d+)?|\.\d+)(?P<p>meg|MEG|Meg|[pnumkKMGPNU]?)(?P<u>{_OHM}|F|f|H|h|Hz|hz|HZ)?"
    r"(?:@(?P<at>\d+(?:\.\d+)?[kMG]?Hz))?$"
)
_RKM = re.compile(r"^(?P<a>\d+)(?P<p>[pnumkKMGRrPNU])(?P<b>\d{1,2})(?P<u>Ω|ohms?|R|F|H)?$")
_RATING = re.compile(
    r"^(?P<n>\d+(?:\.\d+)?|\.\d+|\d+/\d+)(?P<p>[munkKM]?)(?P<u>V|v|A|W|w)(?:DC|AC|dc|ac|rms|DCW)?$"
)
_VOLT_RKM = re.compile(r"^(\d+)[Vv](\d+)$")
_TOLERANCE = re.compile(r"^±?(\d+(?:\.\d+)?)%$")
_ABS_TOLERANCE = re.compile(r"^±(\d+(?:\.\d+)?)pF$", re.IGNORECASE)
_WIDE_TOLERANCE = re.compile(r"^[-+±]?(\d+)%?[/~](?:\+|-)?(\d+)%$")
_DIELECTRIC = re.compile(r"^(X[4-9][DEFPRSTULV]|X8G|Y5[VURP]|Z5[UV]|C0[GHJK]|U2J)$")
_CODE = re.compile(r"^C[1-9]\d{2,9}$")

CLASS_1 = ("C0G", "C0H", "C0J", "C0K", "U2J", "X8G")


def dielectric_name(text: str) -> str:
    """``NP0``, ``NPO`` and ``COG`` are C0G. "" when *text* is no dielectric."""
    up = text.upper()
    if up in ("NP0", "NPO", "COG", "C0G"):
        return "C0G"
    return up if _DIELECTRIC.match(up) else ""


def dielectric_ok(have: str, want: str) -> bool:
    """Is *have* at least as good as *want*: temperature range and change both."""
    if not want or have == want:
        return True
    if not have:
        return False
    if have in CLASS_1:
        return True
    if want in CLASS_1:
        return False
    low = {"X": -55, "Y": -30, "Z": 10}
    change = {
        "D": 3.3,
        "E": 4.7,
        "F": 7.5,
        "P": 10,
        "R": 15,
        "S": 22,
        "L": 40,
        "T": 33,
        "U": 56,
        "V": 82,
    }
    try:
        return (
            low[have[0]] <= low[want[0]]
            and int(have[1]) >= int(want[1])
            and change[have[2]] <= change[want[2]]
        )
    except (KeyError, ValueError, IndexError):
        return False


def _read_value(token: str) -> Optional[Tuple[str, float, bool]]:
    """(unit, value, unit was written) of one value token; unit "" when only a
    prefix says it. A bead's ``600R@100MHz`` gives the unit ``Ω@``."""
    m = _RKM.match(token)
    if m:
        prefix = m["p"]
        value = float(f"{m['a']}.{m['b']}")
        unit = m["u"] or ""
        if prefix in "Rr":
            return "Ω", value, True
        prefix = {"K": "k", "P": "p", "N": "n", "U": "u"}.get(prefix, prefix)
        if unit and unit[0] in "oORΩ":
            unit = "Ω"
        value *= PREFIX[prefix]
        written = bool(unit)
        return unit or _unit_of_prefix(prefix), value, written
    m = _VALUE.match(token)
    if not m:
        return None
    prefix, unit = m["p"], m["u"] or ""
    if prefix.lower() == "meg":
        prefix = "M"
    if unit and unit[0] in "oORrΩ":
        if (
            prefix == "M"
            and token.upper() != token
            and token.endswith("ohm")
            and "Mohm" not in token
        ):
            prefix = "m"
        unit = "Ω"
    elif unit:
        unit = {"f": "F", "h": "H"}.get(unit, "Hz" if unit.lower() == "hz" else unit)
    prefix = {"K": "k", "P": "p", "N": "n", "U": "u"}.get(prefix, prefix)
    if unit in ("F", "H") and prefix == "M":
        prefix = "m"
    if not prefix and not unit:
        return None
    if m["at"]:
        return ("Ω@", float(m["n"]) * PREFIX[prefix], True) if unit == "Ω" else None
    value = float(m["n"]) * PREFIX[prefix]
    return unit or _unit_of_prefix(prefix), value, bool(unit)


def _unit_of_prefix(prefix: str) -> str:
    return "Ω" if prefix in ("k", "M", "G", "m") else "F"


def _read_rating(token: str) -> Optional[Tuple[str, float]]:
    m = _VOLT_RKM.match(token)
    if m:
        return "V", float(f"{m[1]}.{m[2]}")
    m = _RATING.match(token)
    if not m:
        return None
    if "/" in m["n"]:
        top, bottom = m["n"].split("/")
        if float(bottom) == 0:
            return None
        base = float(top) / float(bottom)
    else:
        base = float(m["n"])
    return m["u"].upper(), base * PREFIX[{"K": "k"}.get(m["p"], m["p"])]


# --------------------------------------------------------------------------- #
# Packages
# --------------------------------------------------------------------------- #

CHIP_METRIC = {
    "01005": "0402",
    "0201": "0603",
    "0402": "1005",
    "0603": "1608",
    "0805": "2012",
    "1206": "3216",
    "1210": "3225",
    "1806": "4516",
    "1808": "4520",
    "1812": "4532",
    "2010": "5025",
    "2220": "5750",
    "2512": "6332",
}
_CHIP = re.compile(
    r"^(?:(?:R|C|L|D|FB|LED|FUSE)_?)?(01005|0201|0402|0603|0805|1206|1210|1806|1808|1812|2010|"
    r"2220|2512)(?:\(\d{4}\)|_\d{4}METRIC.*)?$"
)
_ARRAY = re.compile(
    r"^(?:.*_)?(?:(0201|0402|0603|0805|1206)X([248])|([248])X(0201|0402|0603|0805|1206))(?:_.*)?$"
)
_BODY = re.compile(r"(\d+(?:\.\d+)?)X(\d+(?:\.\d+)?)")
_GULL = {
    "SOIC": "SOIC",
    "SOP": "SOIC",
    "SO": "SOIC",
    "SOJ": "SOJ",
    "TSSOP": "TSSOP",
    "HTSSOP": "TSSOP",
    "MSOP": "MSOP",
    "HMSOP": "MSOP",
    "VSSOP": "MSOP",
    "SSOP": "SSOP",
    "QSOP": "QSOP",
    "ESOP": "SOIC",
    "HSOP": "SOIC",
    "HSOIC": "SOIC",
}


@lru_cache(maxsize=20000)
def package_of(text: str) -> str:
    """One name for a package, from a catalogue, a KiCad footprint or a person.

    ``SOT23-6``, ``SOT-26`` and ``TSOT-23-6L`` are ``SOT-23-6``;
    ``Resistor_SMD:R_0402_1005Metric`` is ``0402``; ``QFN-32-EP(5x5)`` is
    ``QFN-32 5x5``. "" when the name says nothing certain about the pads.
    """
    name = clean(text).strip().split(":")[-1].upper().replace(" ", "")
    if not name or name in ("-", "SMD", "SMT"):
        return ""
    m = _CHIP.match(name)
    if m:
        return m[1]
    m = _ARRAY.match(name)
    if m:
        return f"{m[1] or m[4]}x{m[2] or m[3]}"
    flat = name.replace("_", "-")
    aliases = re.split(r"[()]", flat)
    for alias in [flat, *aliases]:
        found = _known_package(alias, name)
        if found:
            return found
    return ""


def _known_package(flat: str, full: str) -> str:
    m = re.match(r"^(?:TSOT|SOT)-?23(?:-THIN)?(?:-(\d))?L?(?:-|$|\()", flat + "-")
    if m:
        return f"SOT-23-{m[1] or 3}"
    if re.match(r"^(SOT-?25|SC-?74A)(-|$)", flat):
        return "SOT-23-5"
    if re.match(r"^(SOT-?26|SC-?74|TSOP-6)(-|$)", flat):
        return "SOT-23-6"
    if re.match(r"^(TO-?236|SC-?59)(-|$)", flat):
        return "SOT-23-3"
    m = re.match(r"^SC-?70(?:-(\d))?L?(?:-|$)", flat)
    if m:
        return f"SC-70-{m[1] or 3}"
    for old, new in (
        ("SOT-?323", 3),
        ("SOT-?353", 5),
        ("SC-?88A", 5),
        ("SOT-?363", 6),
        ("SC-?88", 6),
    ):
        if re.match(rf"^{old}(-|$)", flat):
            return f"SC-70-{new}"
    m = re.match(r"^SOT-?223(?:-(\d))?", flat)
    if m:
        return "SOT-223" if m[1] in (None, "3", "4") else f"SOT-223-{m[1]}"
    m = re.match(r"^SOT-?89(?:-(\d))?", flat)
    if m:
        return f"SOT-89-{m[1] or 3}"
    m = re.match(r"^SOT-?(523|543|553|563|723|666)", flat)
    if m:
        return f"SOT-{m[1]}"
    m = re.match(r"^(?:D-)?SOD-?(\d{2,3})(FL|HE|F|W)?(?:-|$)", flat)
    if m:
        return f"SOD-{m[1]}" + {"FL": "F", "HE": "F"}.get(m[2] or "", m[2] or "")
    m = re.match(r"^(?:D-)?(MINIMELF|LL-?34)$", flat)
    if m:
        return "SOD-80"
    for pattern, case in (
        (r"^(D-)?SMA(-|$)|^DO-?214AC", "SMA"),
        (r"^(D-)?SMB(-|$)|^DO-?214AA", "SMB"),
        (r"^(D-)?SMC(-|$)|^DO-?214AB", "SMC"),
        (r"^(D-)?SMAF(-|$)", "SMAF"),
        (r"^(D-)?SMBF(-|$)", "SMBF"),
        (r"^(D-)?SMF(-|$)", "SMF"),
    ):
        if re.match(pattern, flat):
            return case
    m = re.match(r"^(TO-?252|DPAK|TO-?263|D2PAK)(?:-(\d))?", flat)
    if m:
        base = "TO-252" if "252" in m[1] or m[1] == "DPAK" else "TO-263"
        return base if m[2] in (None, "2", "3") else f"{base}-{m[2]}"
    m = re.match(r"^([A-Z]*?)(SOIC|SOP|SO)-?(\d{1,2})(W?)(?:-|$|L)", flat)
    if m and (m[1] + m[2]) in _GULL:
        return _gull_package(m[1] + m[2], int(m[3]), m[4], flat, full)
    m = re.match(r"^[A-Z]*?(QFN|DFN|SON|LFCSP|LGA)-?(\d+)", flat)
    if m:
        body = _BODY.search(full)
        family = "LGA" if m[1] == "LGA" else "QFN"
        return f"{family}-{m[2]}" + (f" {_dims(body[1], body[2])}" if body else "")
    m = re.match(r"^[A-Z]*?QFP-?(\d+)", flat)
    if m:
        body = _BODY.search(full)
        return f"QFP-{m[1]}" + (f" {_dims(body[1], body[2])}" if body else "")
    m = re.match(r"^SMD-?(1612|2012|2016|2520|3215|3225|5032|6035|7050)-?(\d)P", flat)
    if m:
        return f"XTAL-{m[1]}-{m[2]}"
    if flat.startswith("CRYSTAL-SMD"):
        pins, body = re.search(r"-(\d)PIN", flat), _BODY.search(full)
        if pins and body:
            size = "".join(f"{float(x) * 10:.0f}" for x in body.groups())
            return f"XTAL-{size}-{pins[1]}"
    if re.match(r"^(HC-?49-?SMD|HC-?49U?S-?SMD)", flat) or flat.startswith("CRYSTAL-SMD-HC49-SD"):
        return "HC49-SMD"
    m = re.match(r"^(?:CASE-[A-Z]-|CP-EIA-)(\d{4})", flat)
    if m:
        return f"EIA-{m[1]}"
    m = re.match(r"^(?:SMD,D|CP-ELEC-)(\d+(?:\.\d+)?)X", flat)
    if m:
        return f"CAN-D{float(m[1]):g}"
    m = re.match(r"^DIP-?(\d+)", flat)
    if m:
        return f"DIP-{m[1]}"
    m = re.match(r"^TO-?(92|220|247|126|251)(?:-|$|[A-Z])", flat)
    if m:
        pins = re.match(r"^TO-?\d+[A-Z]*-(\d)", flat)
        return f"TO-{m[1]}-{pins[1] if pins else 3}"
    return ""


def _dims(a: str, b: str) -> str:
    x, y = sorted((float(a), float(b)))
    return f"{x:g}x{y:g}"


def _gull_package(letters: str, pins: int, wide: str, flat: str, full: str) -> str:
    family = _GULL[letters]
    pad = " EP" if letters[0] in "EH" or re.search(r"-EP|-\d?EP", flat) else ""
    if family == "MSOP" and re.search(r"2(\.\d)?X3(\.1)?MM", full):
        return f"VSSOP-{pins} 2x3"
    if family != "SOIC":
        return f"{family}-{pins}{pad}"
    width = ""
    if wide or re.search(r"300MIL|7\.5\d*X", full):
        width = " wide"
    elif re.search(r"20[89]MIL|5\.[23]\d*X|X5\.[23]", full):
        width = " 5.3mm"
    elif re.search(r"4\.[4-6]\d*X", full):
        width = " 4.4mm"
    elif pins >= 18 and not re.search(r"150MIL|3\.9X", full):
        width = " wide"
    return f"SOIC-{pins}{width}{pad}"


_NOISE_IN_FOOTPRINT = re.compile(
    r"^(\d+X\d+|P?\d+(\.\d+)?(X\d+(\.\d+)?)*MM|[A-Z]?\d+(\.\d+)?MM|\d{4}METRIC|EP.*|PAD.*)$"
)


def _squash(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", clean(text).upper())


def fits(footprint: str, package: str, mpn: str = "") -> Tuple[Optional[bool], str]:
    """Do the pads of KiCad's *footprint* take a part in *package*?

    True, False, or None when the names do not tell; the text says why.
    """
    name = str(footprint or "").split(":")[-1]
    if not name:
        return None, "no footprint assigned"
    code = _squash(mpn)
    named = False
    for piece in [name, *name.split("_")]:
        flat = _squash(piece)
        if (
            len(flat) >= 5
            and re.search(r"\d", flat)
            and re.search(r"[A-Z]", flat)
            and not _NOISE_IN_FOOTPRINT.match(piece.upper())
            and not package_of(piece)
            and code
            and (code.startswith(flat) or (len(code) >= 5 and code in flat))
        ):
            named = True
    if named:
        return True, "footprint is named after the part"
    pads, part = package_of(name), package_of(package)
    if pads and part:
        if pads == part:
            return True, ""
        a, b = pads.split(" "), part.split(" ")
        if a[0] == b[0] and a[0].startswith(("QFN", "QFP", "LGA")) and (len(a) == 1 or len(b) == 1):
            return None, f"body size not given ({package})"
        if {pads, part} <= {"SOD-123F", "SMF"}:
            return True, ""
        return False, f"part is {package}, footprint takes {pads}"
    if _squash(package) and len(_squash(package)) >= 4 and _squash(package) in _squash(name):
        return True, ""
    if pads and package and package not in ("-", "SMD"):
        size = re.match(r"^SMD,(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)mm", package)
        if pads in CHIP_METRIC and size:
            metric = CHIP_METRIC[pads]
            long, short = float(metric[:2]) / 10, float(metric[2:]) / 10
            real = sorted((float(size[1]), float(size[2])), reverse=True)
            if abs(real[0] - long) > 0.5 or abs(real[1] - short) > 0.5:
                return False, f"part is {package}, footprint takes {pads}"
    return None, f"package '{package or '?'}' does not tell the pads; compare with the datasheet"


# Chip sizes KiCad's libraries lack, by kind.
_RARE = ("1806", "1808", "2220")
_NOT_IN_KICAD = {
    "C": ("1806", "2010", "2512"),
    "L": ("1808", "2220"),
    "FB": ("1808", "2220"),
}


def footprints_for(package: str, kind: str = "") -> List[str]:
    """KiCad's own footprints that take *package*; [] when none is certain."""
    pkg = package_of(package)
    if pkg in CHIP_METRIC:
        size = f"{pkg}_{CHIP_METRIC[pkg]}Metric"
        names = {
            "R": f"Resistor_SMD:R_{size}",
            "C": f"Capacitor_SMD:C_{size}",
            "L": f"Inductor_SMD:L_{size}",
            "FB": f"Inductor_SMD:L_{size}",
            "LED": f"LED_SMD:LED_{size}",
            "D": f"Diode_SMD:D_{size}",
        }
        wanted = [kind] if kind in names else ["R", "C"]
        return [names[k] for k in wanted if pkg not in _NOT_IN_KICAD.get(k, _RARE)]
    m = re.match(r"^(\d{4})x([48])$", pkg)
    if m:
        return [f"Resistor_SMD:R_Array_Convex_{m[2]}x{m[1]}"]
    fixed = {
        "SOT-23-3": ["Package_TO_SOT_SMD:SOT-23"],
        "SOT-23-5": ["Package_TO_SOT_SMD:SOT-23-5"],
        "SOT-23-6": ["Package_TO_SOT_SMD:SOT-23-6"],
        "SOT-23-8": ["Package_TO_SOT_SMD:SOT-23-8"],
        "SC-70-3": ["Package_TO_SOT_SMD:SOT-323_SC-70"],
        "SC-70-5": ["Package_TO_SOT_SMD:SOT-353_SC-70-5"],
        "SC-70-6": ["Package_TO_SOT_SMD:SOT-363_SC-70-6"],
        "SOT-223": ["Package_TO_SOT_SMD:SOT-223-3_TabPin2", "Package_TO_SOT_SMD:SOT-223"],
        "SOT-89-3": ["Package_TO_SOT_SMD:SOT-89-3"],
        "TO-252": ["Package_TO_SOT_SMD:TO-252-2"],
        "TO-263": ["Package_TO_SOT_SMD:TO-263-2"],
        "SMA": ["Diode_SMD:D_SMA"],
        "SMB": ["Diode_SMD:D_SMB"],
        "SMC": ["Diode_SMD:D_SMC"],
        "SMF": ["Diode_SMD:D_SMF"],
        "SOD-123": ["Diode_SMD:D_SOD-123"],
        "SOD-123F": ["Diode_SMD:D_SOD-123F"],
        "SOD-323": ["Diode_SMD:D_SOD-323"],
        "SOD-323F": ["Diode_SMD:D_SOD-323F"],
        "SOD-523": ["Diode_SMD:D_SOD-523"],
        "SOD-80": ["Diode_SMD:D_MiniMELF"],
        "SOIC-8": ["Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"],
        "SOIC-8 5.3mm": ["Package_SO:SOIC-8_5.3x5.3mm_P1.27mm"],
        "SOIC-14": ["Package_SO:SOIC-14_3.9x8.7mm_P1.27mm"],
        "SOIC-16": ["Package_SO:SOIC-16_3.9x9.9mm_P1.27mm"],
        "SOIC-16 wide": ["Package_SO:SOIC-16W_7.5x10.3mm_P1.27mm"],
        "MSOP-8": ["Package_SO:MSOP-8_3x3mm_P0.65mm"],
        "MSOP-10": ["Package_SO:MSOP-10_3x3mm_P0.5mm"],
        "TSSOP-8": ["Package_SO:TSSOP-8_4.4x3mm_P0.65mm"],
        "TSSOP-14": ["Package_SO:TSSOP-14_4.4x5mm_P0.65mm"],
        "TSSOP-16": ["Package_SO:TSSOP-16_4.4x5mm_P0.65mm"],
        "TSSOP-20": ["Package_SO:TSSOP-20_4.4x6.5mm_P0.65mm"],
        "QFP-32 7x7": ["Package_QFP:LQFP-32_7x7mm_P0.8mm"],
        "QFP-48 7x7": ["Package_QFP:LQFP-48_7x7mm_P0.5mm"],
        "QFP-64 10x10": ["Package_QFP:LQFP-64_10x10mm_P0.5mm"],
        "QFP-100 14x14": ["Package_QFP:LQFP-100_14x14mm_P0.5mm"],
        "XTAL-3225-4": ["Crystal:Crystal_SMD_3225-4Pin_3.2x2.5mm"],
        "XTAL-3215-2": ["Crystal:Crystal_SMD_3215-2Pin_3.2x1.5mm"],
        "XTAL-2016-4": ["Crystal:Crystal_SMD_2016-4Pin_2.0x1.6mm"],
        "XTAL-5032-2": ["Crystal:Crystal_SMD_5032-2Pin_5.0x3.2mm"],
        "EIA-3216": ["Capacitor_Tantalum_SMD:CP_EIA-3216-18_Kemet-A"],
        "EIA-3528": ["Capacitor_Tantalum_SMD:CP_EIA-3528-21_Kemet-B"],
        "EIA-6032": ["Capacitor_Tantalum_SMD:CP_EIA-6032-28_Kemet-C"],
        "EIA-7343": ["Capacitor_Tantalum_SMD:CP_EIA-7343-31_Kemet-D"],
        "DIP-8": ["Package_DIP:DIP-8_W7.62mm"],
    }
    return fixed.get(pkg, [])


# --------------------------------------------------------------------------- #
# Texts written by people
# --------------------------------------------------------------------------- #

_KIND_WORDS = {
    "resistor": "R",
    "resistors": "R",
    "res": "R",
    "capacitor": "C",
    "capacitors": "C",
    "cap": "C",
    "caps": "C",
    "ceramic": "C",
    "mlcc": "C",
    "tantalum": "C",
    "electrolytic": "C",
    "inductor": "L",
    "inductors": "L",
    "choke": "L",
    "ferrite": "FB",
    "bead": "FB",
    "beads": "FB",
    "crystal": "Y",
    "crystals": "Y",
    "xtal": "Y",
}
_STYLE_WORDS = {
    "ceramic": "mlcc",
    "mlcc": "mlcc",
    "tantalum": "tantalum",
    "electrolytic": "electrolytic",
}
_NOISE_WORDS = {"smd", "smt", "chip", "the", "and", "with", "for", "surface", "mount", "part"}
_UNIT_WORD = re.compile(
    r"^(?:[pnumkKMG]?(?:F|H|Hz|V|A|W|Ω|[oO]hms?|OHMS?)|[kKM]|%|[pnu])$",
)


def read_text(text: object, kind: str = "") -> Spec:
    """A search text or a symbol's value: ``"10uF 0402 X7R 16V"``.

    *kind* is what the caller knows already (from the reference letter); a unit
    or a word in the text wins over it.
    """
    spec = Spec(kind=kind)
    tokens = _tokens(clean(text))
    for token in tokens:
        low = token.lower()
        if low in _KIND_WORDS:
            spec.kind = _KIND_WORDS[low]
            spec.style = _STYLE_WORDS.get(low, spec.style)
    pending: List[Tuple[str, str, float, bool]] = []
    for token in tokens:
        if token.lower() in _KIND_WORDS or token.lower() in _NOISE_WORDS:
            continue
        if _read_token(token, spec, pending):
            continue
        pieces = [p for p in re.split(r"[/_;|]", token) if p]
        if len(pieces) > 1:
            trial, trial_pending = replace(spec, words=[], codes=[], typed=[*spec.typed]), []
            if all(_read_token(p, trial, trial_pending) for p in pieces):
                trial.words, trial.codes = spec.words, spec.codes + trial.codes
                spec = trial
                pending += trial_pending
                continue
        spec.words.append(token)
    _settle(spec, pending)
    return spec


def _tokens(text: str) -> List[str]:
    raw = [t for t in re.split(r"[\s,;]+", text) if t]
    out: List[str] = []
    for token in raw:
        if out and _UNIT_WORD.match(token) and re.match(r"^±?(\d+(\.\d+)?|\d+/\d+)$", out[-1]):
            out[-1] += token
        elif token not in ("-", "|", "/", "&", "±"):
            out.append(token)
    return [p for t in out for p in _split_tolerance(t)]


def _split_tolerance(token: str) -> List[str]:
    m = re.match(r"^(\d[\w.]*?)(±\d.*)$", token)
    return [m[1], m[2]] if m else [token]


def _read_token(token: str, spec: Spec, pending: List[Tuple[str, str, float, bool]]) -> bool:
    bare = token.lstrip("≥>=~")
    m = _TOLERANCE.match(bare.lstrip("≤<"))
    if m:
        spec.tolerance = float(m[1])
        return True
    m = _WIDE_TOLERANCE.match(bare)
    if m:
        spec.tolerance = max(float(m[1]), float(m[2]))
        return True
    m = _ABS_TOLERANCE.match(bare)
    if m:
        pending.append(("tol", token, float(m[1]) * 1e-12, True))
        return True
    if _CODE.match(token) and not _CHIP.match(token):
        spec.codes.append(token)
        return True
    dielectric = dielectric_name(token)
    if dielectric:
        spec.dielectric, spec.kind = dielectric, "C"
        spec.style = spec.style or "mlcc"
        return True
    package = package_of(token)
    if package:
        spec.package = package
        return True
    if _CODE.match(token):
        spec.codes.append(token)
        return True
    rating = _read_rating(bare)
    if rating:
        unit, value = rating
        name = {"V": "voltage", "A": "current", "W": "power"}[unit]
        setattr(spec, name, value)
        spec.typed.append(quantity(value, unit))
        return True
    if re.match(r"^±?\d+ppm(/.*)?$", bare):
        return True
    read = _read_value(bare)
    if read:
        pending.append((read[0], token, read[1], read[2]))
        return True
    m = re.match(r"^[Rr](\d{2,4})$", token)
    if m and spec.kind in ("R", ""):
        pending.append(("Ω", token, float(f"0.{m[1]}"), True))
        return True
    return False


def _settle(spec: Spec, pending: List[Tuple[str, str, float, bool]]) -> None:
    """Turn the value tokens into the value, once the whole text is known."""
    for unit, token, value, written in pending:
        if unit == "tol":
            continue
        if unit == "Ω@":
            spec.kind, spec.value = "FB", value
            continue
        if unit == "Hz":
            if spec.value is None:
                spec.value, spec.kind = value, "Y"
            continue
        if not written and spec.kind == "L":
            unit = "H"
        if not written and spec.kind == "C" and unit == "Ω":
            spec.words.append(token)
            continue
        if spec.value is not None:
            if unit == "Ω" and spec.kind == "L":
                spec.dcr = value
            else:
                spec.words.append(token)
            continue
        if unit == "Ω":
            if spec.kind == "L":
                spec.dcr = value
                continue
            spec.kind = spec.kind if spec.kind in ("R", "FB", "RN") else "R"
        else:
            spec.kind = {"F": "C", "H": "L"}[unit]
        spec.value = value
    for unit, _token, value, _w in pending:
        if unit == "tol" and spec.value:
            spec.tolerance = round(100 * value / spec.value, 2)
    if spec.kind == "Y" and not spec.package:
        for word in list(spec.words):
            m = re.match(r"^(2016|2520|3215|3225|5032|7050)$", word)
            if m:
                pins = 2 if m[1] in ("3215", "5032") else 4
                spec.package = f"XTAL-{m[1]}-{pins}"
                spec.words.remove(word)


# --------------------------------------------------------------------------- #
# Catalogue rows
# --------------------------------------------------------------------------- #

_ATTR = re.compile(
    r"(?<![\w.,~@±+\-/、≤<])(\d+(?:\.\d+)?)([pnumkMG]?)(Ω|F|Hz|H|V|A|W)(@100MHz)?(?![\w~/、@.])"
)
_ROW_TOLERANCE = re.compile(r"(?:±|~\+)(\d+(?:\.\d+)?)%")
_ROW_ABS_TOLERANCE = re.compile(r"±(\d+(?:\.\d+)?)pF")
_ROW_DIELECTRIC = re.compile(
    r"(?<![\w、])(X[4-9][DEFPRSTULV]|X8G|Y5[VURP]|Z5[UV]|C0[GHJK]|U2J|NP0|NPO|COG)(?![\w、])"
)

_KIND_OF_CATEGORY: Tuple[Tuple[str, str, str], ...] = (
    ("resistor network", "RN", ""),
    ("potentiometer", "RV", ""),
    ("chip resistor", "R", ""),
    ("through hole resistor", "R", ""),
    ("current sense resistor", "R", ""),
    ("aluminum case/porcelain", "R", ""),
    ("multilayer ceramic", "C", "mlcc"),
    ("tantalum capacitor", "C", "tantalum"),
    ("aluminum", "C", "electrolytic"),
    ("horn-type electrolytic", "C", "electrolytic"),
    ("solid capacitor", "C", "electrolytic"),
    ("capacitor network", "CN", ""),
    ("feed through capacitor", "CN", ""),
    ("capacitor", "C", "other"),
    ("power inductor", "L", ""),
    ("inductors (smd)", "L", ""),
    ("through hole inductor", "L", ""),
    ("ferrite bead", "FB", ""),
    ("crystal oscillator", "X", ""),
    ("oscillator", "X", ""),
    ("crystals", "Y", ""),
    ("rgb led", "RGB", ""),
    ("led indication", "LED", ""),
    ("light emitting diode", "LED", ""),
    ("schottky", "D", ""),
    ("zener", "Z", ""),
    ("bridge rectifier", "BR", ""),
    ("switching diode", "D", ""),
    ("diodes - general purpose", "D", ""),
    ("fast recovery", "D", ""),
)


@lru_cache(maxsize=4000)
def kind_of_category(text: str) -> Tuple[str, str]:
    low = text.lower()
    for needle, kind, style in _KIND_OF_CATEGORY:
        if needle in low:
            return kind, style
    return "", ""


@lru_cache(maxsize=50000)
def read_row(description: str, subcategory: str, package: str) -> Spec:
    """The data of one catalogue row. The result is cached: do not change it.

    A row that lists several values (a sample kit) has no value.
    """
    text = clean(description)
    kind, style = kind_of_category(subcategory or "") if subcategory else ("", "")
    if not kind:
        # The category name stands behind the package at the end of the text.
        tail = text.rsplit(package, 1)[-1] if package and package in text else text
        kind, style = kind_of_category(tail)
    spec = Spec(kind=kind, style=style, package=package_of(package or ""))
    values, volts, amps, watts, ohms = [], [], [], [], []
    for num, prefix, unit, at in _ATTR.findall(text):
        value = float(num) * PREFIX[prefix]
        if unit == "V":
            volts.append(value)
        elif unit == "A":
            amps.append(value)
        elif unit == "W":
            watts.append(value)
        elif unit == "Ω":
            if kind == "FB":
                (values if at else ohms).append(value)
            elif kind in ("R", "RN", "RV") and not at:
                values.append(value)
            else:
                ohms.append(value)
        elif not at and unit == {"C": "F", "L": "H", "Y": "Hz", "X": "Hz"}.get(kind):
            values.append(value)
    if len({f"{v:.4g}" for v in values}) == 1:
        spec.value = values[0]
    spec.voltage = max(volts) if volts else None
    spec.currents = tuple(sorted(amps))
    spec.current = min(amps) if amps else None
    spec.power = max(watts) if watts else None
    spec.dcr = min(ohms) if ohms else None
    found = [float(x) for x in _ROW_TOLERANCE.findall(text)]
    if found:
        spec.tolerance = max(found) if kind != "L" else found[0]
    elif spec.value and kind == "C":
        m = _ROW_ABS_TOLERANCE.search(text)
        if m:
            spec.tolerance = round(100 * float(m[1]) * 1e-12 / spec.value, 2)
    m2 = _ROW_DIELECTRIC.search(text)
    if m2:
        spec.dielectric = dielectric_name(m2[1])
    return spec


def describe(spec: Spec) -> str:
    """``10kΩ ±1% 62.5mW 50V``: the data of a passive part, value first."""
    unit = UNIT_OF_KIND.get(spec.kind, "")
    out = []
    if spec.value is not None and unit:
        out.append(quantity(spec.value, unit) + ("@100MHz" if spec.kind == "FB" else ""))
    if spec.dielectric:
        out.append(spec.dielectric)
    if spec.tolerance is not None:
        out.append(f"±{number(spec.tolerance, 3)}%")
    if spec.kind in ("R", "RN") and spec.power:
        out.append(quantity(spec.power, "W"))
    if spec.voltage and spec.kind in ("R", "RN", "C", "CN"):
        out.append(quantity(spec.voltage, "V"))
    if spec.currents and spec.kind in ("L", "FB"):
        out.append("/".join(quantity(a, "A") for a in spec.currents[:2]))
    if spec.dcr and spec.kind in ("L", "FB"):
        out.append(f"DCR {quantity(spec.dcr, 'Ω')}")
    return " ".join(out)


# --------------------------------------------------------------------------- #
# Net voltages
# --------------------------------------------------------------------------- #

_GROUND = re.compile(r"^(?:[ADPS]?GND[ADPS]?\w{0,4}|GND[_-]?\w*|VSS[A]?|0V|EARTH|CHASSIS)$")
_NET_VOLTS = re.compile(
    r"(?<![A-Z0-9.])([+-]?)(\d{1,3})(?:V(\d{1,2})|\.(\d{1,2})V|V)A?(?![A-Z0-9])"
)


def net_voltage(net: str) -> Tuple[Optional[float], str]:
    """The voltage a net's name states: ``/power/+3V3`` -> 3.3, ``GND`` -> 0,
    ``VBUS`` -> 5 (USB). (None, "") when the name says nothing."""
    name = str(net or "").replace("{slash}", "/").split("/")[-1].strip().upper()
    if not name or name.startswith(("NET-(", "UNCONNECTED-(")):
        return None, ""
    if _GROUND.match(name):
        return 0.0, ""
    found = _NET_VOLTS.findall(name.replace("_", " "))
    if len({f[1:] for f in found}) == 1:
        sign, whole, a, b = found[0]
        return float(f"{sign}{whole}.{a or b or 0}"), ""
    m = re.match(r"^V(?:DD|CC)[_-]?(\d)(\d)$", name)
    if m:
        return float(f"{m[1]}.{m[2]}"), ""
    if re.match(r"^(USB[_-]?)?(VBUS|VUSB)([_-]\w+)?$", name):
        return 5.0, "USB"
    return None, ""
