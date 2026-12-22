"""A placed symbol's flags: do not populate, in BOM, on board, in position files,
exclude from simulation.

KiCad keeps them the same on every unit of a part, so setting one here sets it
on all units the sheet holds. Edits are made in the text; every other line
keeps its bytes.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

from commands.dynamic_symbol_loader import DynamicSymbolLoader
from commands.schematic_rectangles import _child_spans, _line_indent
from utils.sexpr_format import iter_child_offsets, match_paren, unescape_sexpr_string
from utils.symbol_instances import _REFERENCE_FIELD

# Parameter name -> (KiCad's token, KiCad's default when a file leaves it out),
# in the order KiCad writes them.
FLAGS: Dict[str, Tuple[str, bool]] = {
    "excludeFromSim": ("exclude_from_sim", False),
    "inBom": ("in_bom", True),
    "onBoard": ("on_board", True),
    "inPosFiles": ("in_pos_files", True),
    "dnp": ("dnp", False),
}
_ORDER = [token for token, _ in FLAGS.values()]


def requested_flags(params: Dict[str, Any]) -> Dict[str, bool]:
    """The flags *params* sets; ValueError if one is neither true nor false."""
    asked = {
        "excludeFromSim": params.get("excludeFromSim"),
        "inBom": params.get("inBom"),
        "onBoard": params.get("onBoard"),
        "inPosFiles": params.get("inPosFiles"),
        "dnp": params.get("dnp"),
    }
    flags = {name: value for name, value in asked.items() if value is not None}
    wrong = [name for name, value in flags.items() if not isinstance(value, bool)]
    if wrong:
        raise ValueError(f"{', '.join(wrong)} must be true or false")
    return flags


def read_flags(content: str, block: str) -> Dict[str, bool]:
    """The flags of the placed symbol *block* on the sheet *content*."""
    spans = _child_spans(block)
    flags = {}
    for name, (token, default) in FLAGS.items():
        if token in spans:
            start, end = spans[token]
            flags[name] = block[start:end].split()[-1] == "yes"
        elif name != "inPosFiles" or DynamicSymbolLoader._supports_kicad10_symbol_tokens(content):
            flags[name] = default
    return flags


def set_flags(content: str, reference: str, flags: Dict[str, bool]) -> str:
    """*content* with *flags* set on every unit of the part *reference*."""
    if "inPosFiles" in flags and not DynamicSymbolLoader._supports_kicad10_symbol_tokens(content):
        raise ValueError("inPosFiles needs a sheet in KiCad 10's format; save this one in KiCad 10")
    edits = []
    for start in iter_child_offsets(content, depth=2):
        if content[start + 1 : start + 9].split(None, 1)[0] != "symbol":
            continue
        end = match_paren(content, start) + 1
        found = _REFERENCE_FIELD.search(content, start, end)
        if found and unescape_sexpr_string(found.group(1)) == reference:
            edits.append((start, end, _with_flags(content[start:end], flags)))
    for start, end, block in reversed(edits):
        content = content[:start] + block + content[end:]
    return content


def _with_flags(block: str, flags: Dict[str, bool]) -> str:
    for name, value in flags.items():
        token = FLAGS[name][0]
        text = f"({token} {'yes' if value else 'no'})"
        spans = _child_spans(block)
        if token in spans:
            start, end = spans[token]
            block = block[:start] + text + block[end + 1 :]
            continue
        place = _ORDER.index(token)
        before = [spans[t] for t in _ORDER[:place] if t in spans]
        after = [spans[t] for t in [*_ORDER[place + 1 :], "uuid"] if t in spans]
        neighbour = before[-1] if before else after[0]
        indent = _line_indent(block, neighbour[0])
        gap = " " if indent is None else f"\n{indent}"
        if before:
            block = block[: neighbour[1] + 1] + gap + text + block[neighbour[1] + 1 :]
        else:
            block = block[: neighbour[0]] + text + gap + block[neighbour[0] :]
    return block
