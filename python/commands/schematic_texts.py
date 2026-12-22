"""Change or delete a free text (a note, a heading) on a schematic sheet.

``list_schematic_texts`` and ``add_schematic_text`` live in ``wire_manager``;
this module adds what a design change needs: correcting a note that is already
there. Like ``schematic_rectangles``, an edit works on the file's text and
rewrites only the fields asked for, so a font face, a thickness, a hyperlink and
every other line keep their bytes. Texts inside ``lib_symbols`` are never touched.

KiCad's parser knows ``left``, ``right``, ``top``, ``bottom`` and ``mirror`` as
justification; there is no ``center``. A centred text simply has no side token,
and a sheet containing ``(justify center ...)`` does not load at all.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import sexpdata
from commands.schematic_rectangles import (
    _child_spans,
    _delete_span,
    _fmt,
    _line_indent,
    _load,
    _number,
    _point,
)
from commands.wire_manager import describe_text
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.sexpr_format import (
    QUOTED_VALUE_SKIP,
    escape_sexpr_string,
    iter_child_offsets,
    match_paren,
)

logger = logging.getLogger("kicad_interface")

_POINT_SHAPES = '[x, y] or {"x": .., "y": ..}'
_HEAD = re.compile(r"\(text\s+(" + QUOTED_VALUE_SKIP + ")")
_AT = re.compile(r"\(at\s+(\S+)\s+(\S+?)(?:\s+(\S+?))?\s*\)")
_LISTED = 30  # texts named in an "unknown uuid" message


def _sheet_texts(content: str) -> List[Tuple[int, int, Dict[str, Any]]]:
    """(start, end inclusive, description) of each free text on the sheet."""
    found = []
    for start in iter_child_offsets(content, depth=2):
        if not re.match(r"\(text\s", content[start : start + 6]):
            continue
        end = match_paren(content, start)
        if end == -1:
            raise ValueError(f"unbalanced (text at offset {start}")
        found.append((start, end, describe_text(sexpdata.loads(content[start : end + 1]))))
    return found


# --- editing one block --------------------------------------------------------


def _append_child(block: str, child: str) -> str:
    """*block* with *child* as its last child, laid out as KiCad does."""
    close = len(block) - 1
    indent = _line_indent(block, close)
    if indent is None:
        return f"{block[:close]} {child})"
    return f"{block[: close - len(indent)]}{indent}\t{child}\n{indent})"


def _edit_child(block: str, tag: str, edit: Callable[[Optional[str]], Optional[str]]) -> str:
    """*block* with its child *tag* replaced by ``edit(child)``.

    *edit* gets None when the block has no such child, and returns None for "no
    such child wanted".
    """
    span = _child_spans(block).get(tag)
    if span is None:
        new = edit(None)
        return block if new is None else _append_child(block, new)
    start, end = span
    new = edit(block[start : end + 1])
    if new is None:
        start, stop = _delete_span(block, start, end)
        before = block[:start]
        return (before if before.endswith("\n") else before.rstrip()) + block[stop:]
    return block[:start] + new + block[end + 1 :]


def _set_flag(font: Optional[str], flag: str, on: bool) -> str:
    """The font block with ``(bold yes)`` / ``(italic yes)`` present or gone."""
    font = font or "(font)"
    children = list(_child_spans(font).values())
    # KiCad 7 and older wrote a bare `bold` token
    for m in reversed(list(re.finditer(rf"\s+{flag}(?=[\s)])", font))):
        if not any(s <= m.start() <= e for s, e in children):
            font = font[: m.start()] + font[m.end() :]
    return _edit_child(font, flag, lambda old: f"({flag} yes)" if on else None)


def _set_side(justify: Optional[str], side: str) -> Optional[str]:
    kept = [t for t in re.findall(r"\w+", justify or "")[1:] if t in ("top", "bottom", "mirror")]
    tokens = ([] if side == "center" else [side]) + kept
    return f"(justify {' '.join(tokens)})" if tokens else None


def _edited(block: str, changes: Dict[str, Any]) -> str:
    if "text" in changes:
        head = _HEAD.match(block)
        if head is None:
            raise ValueError("this text has no quoted string")
        block = f'{block[: head.start(1)]}"{escape_sexpr_string(changes["text"])}"{block[head.end(1) :]}'

    if "position" in changes or "angle" in changes:

        def at(old: Optional[str]) -> str:
            m = _AT.match(old or "(at 0 0 0)")
            if m is None:
                raise ValueError(f"cannot read the position {old}")
            x, y = (
                (_fmt(v) for v in changes["position"]) if "position" in changes else m.groups()[:2]
            )
            angle = _fmt(changes["angle"]) if "angle" in changes else (m.group(3) or "0")
            return f"(at {x} {y} {angle})"

        block = _edit_child(block, "at", at)

    def effects(old: Optional[str]) -> str:
        block = old or "(effects)"
        if "fontSize" in changes:
            size = _fmt(changes["fontSize"])
            block = _edit_child(
                block,
                "font",
                lambda font: _edit_child(
                    font or "(font)", "size", lambda _: f"(size {size} {size})"
                ),
            )
        for flag in ("bold", "italic"):
            if flag in changes:
                on = changes[flag]
                block = _edit_child(block, "font", lambda font: _set_flag(font, flag, on))
        if "justify" in changes:
            block = _edit_child(block, "justify", lambda j: _set_side(j, changes["justify"]))
        return block

    if {"fontSize", "bold", "italic", "justify"} & set(changes):
        block = _edit_child(block, "effects", effects)
    return block


# --- commands -----------------------------------------------------------------


def _requested_changes(params: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    changes: Dict[str, Any] = {}
    text = params.get("text")
    if text is not None:
        if not isinstance(text, str) or not text:
            return {}, "text must be a non-empty string (use delete_schematic_text to remove it)"
        changes["text"] = text
    if params.get("position") is not None:
        point = _point(params["position"])
        if point is None:
            return {}, f"position must be {_POINT_SHAPES}"
        changes["position"] = point
    angle = params.get("angle")
    if angle is not None:
        if not _number(angle) or angle not in (0, 90, 180, 270):
            return {}, "angle must be 0, 90, 180 or 270"
        changes["angle"] = int(angle)
    size = params.get("fontSize")
    if size is not None:
        if not _number(size) or size <= 0:
            return {}, "fontSize must be a number above 0 (mm)"
        changes["fontSize"] = size
    for flag in ("bold", "italic"):
        if params.get(flag) is not None:
            if not isinstance(params[flag], bool):
                return {}, f"{flag} must be true or false"
            changes[flag] = params[flag]
    if params.get("justify") is not None:
        if params["justify"] not in ("left", "center", "right"):
            return {}, "justify must be left, center or right"
        changes["justify"] = params["justify"]
    return changes, None


def _target(
    params: Dict[str, Any],
) -> Tuple[Optional[Path], str, Optional[Dict[str, Any]]]:
    path, error = _load(params)
    if error:
        return None, "", error
    uid = params.get("uuid")
    if not isinstance(uid, str) or not uid.strip():
        message = "uuid is required: the text to change, from list_schematic_texts"
        return None, "", {"success": False, "message": message}
    return path, uid, None


def _unknown(uid: str, found: List[Tuple[int, int, Dict[str, Any]]]) -> Dict[str, Any]:
    def label(d: Dict[str, Any]) -> str:
        line = str(d["text"]).split("\n")[0]
        return f'{d["uuid"]} "{line[:40]}"'

    names = "; ".join(label(d) for _, _, d in found[:_LISTED]) or "none"
    more = f"; and {len(found) - _LISTED} more" if len(found) > _LISTED else ""
    return {
        "success": False,
        "message": f"No text with uuid {uid} on this sheet. Texts here: {names}{more}",
    }


def edit_schematic_text(params: Dict[str, Any]) -> Dict[str, Any]:
    """Change the wording, place or style of one free text, found by its uuid."""
    path, uid, error = _target(params)
    if path is None:
        return error or {}
    changes, problem = _requested_changes(params)
    if not problem and not changes:
        problem = (
            "nothing to change: give text, position, angle, fontSize, bold, italic and/or justify"
        )
    if problem:
        return {"success": False, "message": problem}
    try:
        content, newline = read_text_preserve_newline(path)
        found = _sheet_texts(content)
        match = next(((s, e) for s, e, d in found if d["uuid"] == uid), None)
        if match is None:
            return _unknown(uid, found)
        start, end = match
        updated = content[:start] + _edited(content[start : end + 1], changes) + content[end + 1 :]
        sexpdata.loads(updated)  # never write a file that no longer parses
        write_text_atomic(path, updated, newline)
        entry = next(d for _, _, d in _sheet_texts(updated) if d["uuid"] == uid)
    except Exception as e:
        logger.error(f"Error editing schematic text: {e}")
        return {"success": False, "message": f"Failed to edit the text: {e}"}
    changed = ", ".join(sorted(changes))
    return {
        "success": True,
        "uuid": uid,
        "text": entry,
        "changed": sorted(changes),
        "message": f"Changed {changed} of text {uid}",
    }


def delete_schematic_text(params: Dict[str, Any]) -> Dict[str, Any]:
    """Delete one free text, found by its uuid."""
    path, uid, error = _target(params)
    if path is None:
        return error or {}
    try:
        content, newline = read_text_preserve_newline(path)
        found = _sheet_texts(content)
        match = next(((s, e, d) for s, e, d in found if d["uuid"] == uid), None)
        if match is None:
            return _unknown(uid, found)
        start, stop = _delete_span(content, match[0], match[1])
        updated = content[:start] + content[stop:]
        sexpdata.loads(updated)
        write_text_atomic(path, updated, newline)
    except Exception as e:
        logger.error(f"Error deleting schematic text: {e}")
        return {"success": False, "message": f"Failed to delete the text: {e}"}
    line = str(match[2]["text"]).split("\n")[0]
    return {
        "success": True,
        "uuid": uid,
        "deleted": match[2],
        "message": f'Deleted text {uid} "{line[:60]}"',
    }
