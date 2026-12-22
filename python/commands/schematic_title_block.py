"""Read and fill in a schematic sheet's title block.

KiCad keeps it as ``(title_block ...)`` right after ``(paper ...)`` and leaves it
out when every field is empty. Each sheet file has its own.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

import sexpdata
from commands.schematic_paper import _find_child
from commands.schematic_rectangles import _delete_span, _line_indent, _load
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.sexpr_format import escape_sexpr_string

logger = logging.getLogger("kicad_interface")

# Parameter name -> KiCad's token, in the order KiCad writes them.
_FIELDS = {"title": "title", "date": "date", "revision": "rev", "company": "company"}
_COMMENTS = tuple(str(n) for n in range(1, 10))


def _read(content: str) -> Dict[str, Any]:
    block: Dict[str, Any] = {**{name: "" for name in _FIELDS}, "comments": {}}
    span = _find_child(content, "title_block")
    if span is None:
        return block
    names = {token: name for name, token in _FIELDS.items()}
    for child in sexpdata.loads(content[span[0] : span[1]])[1:]:
        token = str(child[0])
        if token in names:
            block[names[token]] = str(child[1])
        elif token == "comment" and str(child[2]):
            block["comments"][str(child[1])] = str(child[2])
    return block


def _render(block: Dict[str, Any], indent: Optional[str]) -> str:
    """The block as KiCad lays it out, or "" when there is nothing to write."""
    lines = [
        f'({token} "{escape_sexpr_string(block[name])}")'
        for name, token in _FIELDS.items()
        if block[name]
    ]
    lines += [
        f'(comment {n} "{escape_sexpr_string(block["comments"][n])}")'
        for n in _COMMENTS
        if block["comments"].get(n)
    ]
    if not lines:
        return ""
    if indent is None:
        return f"(title_block {' '.join(lines)})"
    return "(title_block" + "".join(f"\n{indent}\t{line}" for line in lines) + f"\n{indent})"


def _written(content: str, block: Dict[str, Any]) -> str:
    span = _find_child(content, "title_block")
    if span is not None:
        start, stop = span
        text = _render(block, _line_indent(content, start))
        if not text:
            start, stop = _delete_span(content, start, stop - 1)
        return content[:start] + text + content[stop:]
    anchor = _find_child(content, "paper") or _find_child(content, "uuid")
    if anchor is None:
        raise ValueError(
            "no (paper ...) or (uuid ...) at the top level; is this a .kicad_sch file?"
        )
    indent = _line_indent(content, anchor[0])
    text = _render(block, indent)
    if not text:
        return content
    separator = " " if indent is None else "\n" + indent
    return content[: anchor[1]] + separator + text + content[anchor[1] :]


def _requested(params: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
    changes: Dict[str, Any] = {}
    for name in _FIELDS:
        value = params.get(name)
        if value is None:
            continue
        if not isinstance(value, str):
            return {}, f'{name} must be a string ("" clears it)'
        changes[name] = value
    comments = params.get("comments")
    if comments is not None:
        if not isinstance(comments, dict) or not all(isinstance(v, str) for v in comments.values()):
            return {}, 'comments must map a number to a string, as {"1": "first line"}'
        if not all(str(n) in _COMMENTS for n in comments):
            return {}, "comments are numbered 1 to 9"
        changes["comments"] = {str(n): v for n, v in comments.items()}
    if not changes:
        return {}, "nothing to change: give title, date, revision, company and/or comments"
    return changes, None


def get_schematic_title_block(params: Dict[str, Any]) -> Dict[str, Any]:
    """Title, date, revision, company and comments of one sheet."""
    path, error = _load(params)
    if path is None:
        return error or {}
    try:
        content, _ = read_text_preserve_newline(path)
        return {"success": True, "titleBlock": _read(content)}
    except Exception as e:
        logger.error(f"Error reading title block: {e}")
        return {"success": False, "message": f"Failed to read the title block: {e}"}


def set_schematic_title_block(params: Dict[str, Any]) -> Dict[str, Any]:
    """Change the given fields of a sheet's title block; an empty string clears one."""
    path, error = _load(params)
    if path is None:
        return error or {}
    changes, problem = _requested(params)
    if problem:
        return {"success": False, "message": problem}
    try:
        content, newline = read_text_preserve_newline(path)
        block = _read(content)
        comments = {**block["comments"], **changes.pop("comments", {})}
        updated = _written(content, {**block, **changes, "comments": comments})
        sexpdata.loads(updated)  # never write a file that no longer parses
        write_text_atomic(path, updated, newline)
        return {
            "success": True,
            "titleBlock": _read(updated),
            "message": "Title block updated",
        }
    except Exception as e:
        logger.error(f"Error setting title block: {e}")
        return {"success": False, "message": f"Failed to set the title block: {e}"}
