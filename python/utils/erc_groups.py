"""KiCad's ERC violations grouped so that a reply can be complete and short.

34 open pins of one chip are one group, "U1: 4 IO4, 5 IO5, ...", instead of 34
lines "[error] Pin not connected @ (x, y)" that do not say which pin is meant.
"""

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

# "Symbol U1 Pin 27 [IO0, Bidirectional, Line]", "Symbol U1 Hidden pin 3 [VCC, ...]".
# A pin without a name has only its type and shape in the brackets.
_PIN_ITEM = re.compile(
    r"^Symbol (?P<ref>\S+) (?:hidden )?pin (?P<pin>\S+)(?: \[(?P<about>.*)\])?$", re.I
)

SEVERITY_ORDER = {"error": 0, "warning": 1}


def pin_of(description: str) -> Optional[Tuple[str, str, str]]:
    """``(reference, pin number, pin name)`` of an ERC item that is a symbol's pin."""
    found = _PIN_ITEM.match(description or "")
    if not found:
        return None
    about = (found["about"] or "").rsplit(", ", 2)
    name = about[0] if len(about) == 3 and about[0] not in ("~", found["pin"]) else ""
    return found["ref"], found["pin"], name


def _number(value: Any) -> str:
    return f"{round(float(value or 0), 4):g}" if value is not None else "?"


def _place(item: Dict[str, Any]) -> str:
    pos = item.get("pos")
    return f"({_number(pos.get('x'))}, {_number(pos.get('y'))})" if isinstance(pos, dict) else ""


def describe_item(item: Dict[str, Any]) -> str:
    """``U1.27 IO0`` for a pin; anything else as KiCad words it, with its position."""
    text = item.get("description") or ""
    pin = pin_of(text)
    if pin:
        return f"{pin[0]}.{pin[1]}" + (f" {pin[2]}" if pin[2] else "")
    return " ".join(part for part in (text, _place(item)) if part)


def _says_the_same(kind: str, message: str) -> bool:
    """Whether a type name already tells what the message says (pin_not_connected)."""
    return kind.replace("_", " ").lower() == message.lower().strip()


def _where(violations: List[Dict[str, Any]]) -> List[str]:
    """Every violation of a group, pins of one part put together under its reference."""
    by_part: Dict[str, List[str]] = {}
    entries: List[str] = []
    for violation in violations:
        items = violation.get("items") or []
        pin = pin_of(items[0].get("description", "")) if len(items) == 1 else None
        if pin is None:
            entries.append(" + ".join(filter(None, map(describe_item, items))) or "no place given")
            continue
        if pin[0] not in by_part:
            by_part[pin[0]] = []
        by_part[pin[0]].append(f"{pin[1]} {pin[2]}".rstrip())
    parts = [
        f"{ref}.{pins[0]}" if len(pins) == 1 else f"{ref}: {', '.join(pins)}"
        for ref, pins in by_part.items()
    ]
    return parts + entries


def group_violations(sheets: Iterable[Tuple[str, List[Dict[str, Any]]]]) -> List[Dict[str, Any]]:
    """Groups of equal type, severity, sheet and message, errors first, none left out."""
    groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
    for sheet, violations in sheets:
        for v in violations:
            key = (
                str(v.get("severity", "error")),
                str(v.get("type", "unknown")),
                sheet,
                str(v.get("description", "")),
            )
            groups.setdefault(key, []).append(v)
    ordered = sorted(groups.items(), key=lambda g: SEVERITY_ORDER.get(g[0][0], 2))
    return [
        {
            "type": kind,
            "severity": severity,
            "sheet": sheet,
            "count": len(violations),
            "message": "" if _says_the_same(kind, message) else message,
            "where": _where(violations),
        }
        for (severity, kind, sheet, message), violations in ordered
    ]
