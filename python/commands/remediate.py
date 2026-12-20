"""Saved-board DRC remediation helpers for the kicad-mcp server.

Three file-based mutators for a saved ``.kicad_pcb`` (no ``pcbnew`` SWIG):

* :func:`add_fiducials` — embed fiducial footprints from the installed KiCad
  footprint library, explicitly positioned or inset from the Edge.Cuts bbox.
* :func:`mirror_back_side_text` — add ``mirror`` to back-side text effects so
  KiCad's ``nonmirrored_text_on_back_layer`` DRC warning clears.
* :func:`auto_place_footprint_texts` — move footprint Reference/Value silk
  text anchors that sit on a pad to a candidate outside the footprint bbox.

Design rules followed here:

* All three commands edit the saved board file directly (never through SWIG),
  so every mutator refuses to run while a ``*.lck`` file is present and writes
  atomically (temp file in the same directory + ``os.replace``).
* Edits are surgical: only the affected node text changes; unrelated bytes are
  preserved. The whole result is re-parsed with :func:`quality.parse_sexp`
  before it replaces the board.
* Every mutator accepts ``dry_run`` (default False) and returns a ``coverage``
  dict naming the limits of the heuristic.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import sexpdata

from commands import quality as q

_FID_REF_RE = re.compile(r"^FID(\d+)$", re.IGNORECASE)
_BACK_TEXT_LAYERS = ("B.Cu", "B.SilkS", "B.Mask", "B.Fab")
_SILK_SUFFIX = "SilkS"
_DEFAULT_FOOTPRINT = "Fiducial_1mm_Mask2mm"
_DEFAULT_FIDUCIAL_LIB = "Fiducial"
_FIDUCIAL_INSET_MM = 3.0


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


# ---------------------------------------------------------------------------
# Minimal S-expression scanner with source spans (surgical edits)
# ---------------------------------------------------------------------------


class _Tok:
    __slots__ = ("kind", "start", "end", "raw", "value")

    def __init__(self, kind: str, start: int, end: int, raw: str, value: str) -> None:
        self.kind = kind
        self.start = start
        self.end = end
        self.raw = raw
        self.value = value


class _Node:
    __slots__ = ("start", "end", "head", "atoms", "children", "parent")

    def __init__(self, start: int, parent: Optional["_Node"] = None) -> None:
        self.start = start
        self.end = start
        self.head: Optional[str] = None
        self.atoms: List[_Tok] = []
        self.children: List["_Node"] = []
        self.parent = parent


def _unescape_string(raw_inner: str) -> str:
    out: List[str] = []
    i = 0
    while i < len(raw_inner):
        ch = raw_inner[i]
        if ch == "\\" and i + 1 < len(raw_inner):
            nxt = raw_inner[i + 1]
            out.append({"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _quote_string(value: Any) -> str:
    text = str(value)
    text = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{text}"'


def _fmt_num(value: float) -> str:
    rounded = round(float(value), 4)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def _tokenize(text: str) -> List[_Tok]:
    tokens: List[_Tok] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "(" or ch == ")":
            tokens.append(_Tok(ch, i, i + 1, ch, ch))
            i += 1
            continue
        if ch == '"':
            j = i + 1
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    j += 2
                    continue
                if c == '"':
                    j += 1
                    break
                j += 1
            raw = text[i:j]
            inner = raw[1:-1] if len(raw) >= 2 and raw.endswith('"') else raw[1:]
            tokens.append(_Tok("str", i, j, raw, _unescape_string(inner)))
            i = j
            continue
        j = i
        while j < n and text[j] not in ' \t\r\n()"':
            j += 1
        raw = text[i:j]
        tokens.append(_Tok("atom", i, j, raw, raw))
        i = j
    return tokens


def _parse_tree(text: str) -> _Node:
    root: Optional[_Node] = None
    stack: List[_Node] = []
    for tok in _tokenize(text):
        if tok.kind == "(":
            node = _Node(tok.start, stack[-1] if stack else None)
            if stack:
                stack[-1].children.append(node)
            elif root is None:
                root = node
            stack.append(node)
        elif tok.kind == ")":
            if not stack:
                raise ValueError("unbalanced ')' in S-expression")
            node = stack.pop()
            node.end = tok.end
        elif stack:
            node = stack[-1]
            if node.head is None and tok.kind == "atom":
                node.head = tok.value
            node.atoms.append(tok)
    if stack:
        raise ValueError("unclosed '(' in S-expression")
    if root is None:
        raise ValueError("empty S-expression")
    return root


def _child(node: Optional[_Node], name: str) -> Optional[_Node]:
    if node is None:
        return None
    for kid in node.children:
        if kid.head == name:
            return kid
    return None


def _children(node: Optional[_Node], name: str) -> List[_Node]:
    if node is None:
        return []
    return [kid for kid in node.children if kid.head == name]


def _walk(node: _Node) -> Iterable[_Node]:
    yield node
    for kid in node.children:
        yield from _walk(kid)


def _atom(node: _Node, index: int) -> Optional[str]:
    if len(node.atoms) <= index:
        return None
    return node.atoms[index].value


def _num(text: Optional[str]) -> Optional[float]:
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _apply_edits(text: str, edits: List[Tuple[int, int, str]]) -> str:
    """Apply non-overlapping ``(start, end, replacement)`` edits."""
    ordered = sorted(edits, key=lambda item: item[0], reverse=True)
    out = text
    limit = len(text)
    for start, end, replacement in ordered:
        if start < 0 or end < start or end > len(text):
            raise ValueError("edit span out of range")
        if end > limit:
            raise ValueError("overlapping edits")
        out = out[:start] + replacement + out[end:]
        limit = start
    return out


def _validate_text(text: str) -> Optional[str]:
    try:
        parsed = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return str(exc)
    if q.head(parsed) != "kicad_pcb":
        return "root node is not (kicad_pcb ...)"
    return None


def _commit_board_text(board_path: Path, new_text: str, dry_run: bool) -> Optional[str]:
    """Validate and (unless dry_run) atomically replace ``board_path``."""
    if dry_run:
        return _validate_text(new_text)
    directory = board_path.parent
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(directory), prefix=f".{board_path.name}.", suffix=".tmp"
        )
    except OSError as exc:
        return str(exc)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(new_text)
            handle.flush()
            os.fsync(handle.fileno())
        parsed = q.parse_sexp(temp_path)
        if q.head(parsed) != "kicad_pcb":
            raise ValueError("root node is not (kicad_pcb ...)")
        try:
            shutil.copymode(board_path, temp_path)
        except OSError:
            pass
        os.replace(temp_path, board_path)
        return None
    except Exception as exc:  # noqa: BLE001
        try:
            temp_path.unlink()
        except OSError:
            pass
        return str(exc)


def _lock_failure(board_path: Path) -> Optional[Dict[str, Any]]:
    locks = q.find_lock_files(board_path.parent)
    if not locks:
        return None
    return _fail(
        f"Refusing to modify {board_path}: KiCad lock file(s) present ({', '.join(locks)}). "
        "Close KiCad for this project (or save and close the board) and retry.",
        boardPath=str(board_path),
        lock_files=locks,
    )


def _read_board_text(board_path: Path) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    if not board_path.is_file():
        return None, _fail(f"Board file not found: {board_path}", boardPath=str(board_path))
    try:
        with open(board_path, "r", encoding="utf-8", newline="") as handle:
            return handle.read(), None
    except OSError as exc:
        return None, _fail(
            f"Could not read board {board_path}: {exc}", boardPath=str(board_path)
        )


def _parse_board_tree(
    board_path: Path, text: str
) -> Tuple[Optional[_Node], Optional[Dict[str, Any]]]:
    try:
        root = _parse_tree(text)
    except ValueError as exc:
        return None, _fail(
            f"Board {board_path} is not a parseable S-expression: {exc}",
            boardPath=str(board_path),
        )
    if root.head != "kicad_pcb":
        return None, _fail(
            f"Board {board_path} root node is not (kicad_pcb ...)", boardPath=str(board_path)
        )
    return root, None


# ---------------------------------------------------------------------------
# 1. Fiducials
# ---------------------------------------------------------------------------


def _footprint_search_roots() -> List[Path]:
    env = os.environ.get("KICAD10_FOOTPRINT_DIR")
    if env:
        return [Path(env).expanduser()]
    return [
        Path.home() / ".local/opt/AppDir/share/kicad/footprints",
        Path.home() / ".local/share/kicad/10.0/footprints",
        Path("/usr/share/kicad/footprints"),
        Path("/usr/local/share/kicad/footprints"),
    ]


def _find_library_dir(lib_name: str) -> Tuple[Optional[Path], List[str]]:
    target = f"{lib_name}.pretty"
    roots = _footprint_search_roots()
    searched: List[str] = []
    for root in roots:
        searched.append(str(root))
        bases = [root]
        if (root / "footprints").is_dir():
            bases.insert(0, root / "footprints")
        for base in bases:
            if not base.is_dir():
                continue
            if base.name == target:
                return base, searched
            direct = base / target
            if direct.is_dir():
                return direct, searched
            try:
                for sub in sorted(base.iterdir()):
                    if sub.is_dir() and (sub / target).is_dir():
                        return sub / target, searched
            except OSError:
                continue
    return None, searched


def _split_footprint_spec(spec: Optional[str]) -> Tuple[str, str]:
    raw = (spec or _DEFAULT_FOOTPRINT).strip() or _DEFAULT_FOOTPRINT
    if ":" in raw:
        lib, name = raw.split(":", 1)
    else:
        lib, name = _DEFAULT_FIDUCIAL_LIB, raw
    lib = lib.strip() or _DEFAULT_FIDUCIAL_LIB
    name = name.strip() or _DEFAULT_FOOTPRINT
    if lib.endswith(".pretty"):
        lib = lib[: -len(".pretty")]
    if name.endswith(".kicad_mod"):
        name = name[: -len(".kicad_mod")]
    return lib, name


def _hide_property_edits(prop: _Node) -> List[Tuple[int, int, str]]:
    hide = _child(prop, "hide")
    if hide is not None:
        if len(hide.atoms) >= 2:
            return [(hide.atoms[1].start, hide.atoms[1].end, "yes")]
        if hide.atoms:
            return [(hide.atoms[0].end, hide.atoms[0].end, " yes")]
        return [(hide.start + 1, hide.start + 1, "yes")]
    layer = _child(prop, "layer")
    if layer is not None:
        return [(layer.end, layer.end, " (hide yes)")]
    effects = _child(prop, "effects")
    if effects is not None:
        return [(effects.start, effects.start, "(hide yes) ")]
    return [(prop.end - 1, prop.end - 1, " (hide yes)")]


def _build_fiducial_block(
    lib_text: str,
    lib_name: str,
    fp_name: str,
    reference: str,
    value_name: str,
    x: float,
    y: float,
    layer: str,
    footprint_uuid: str,
) -> str:
    """Return the library footprint as a board-ready footprint S-expression."""
    fp_root = _parse_tree(lib_text)
    if fp_root.head != "footprint":
        raise ValueError("footprint library file does not start with (footprint ...)")
    edits: List[Tuple[int, int, str]] = []

    # Name -> "Lib:Name".
    if len(fp_root.atoms) >= 2:
        edits.append(
            (fp_root.atoms[1].start, fp_root.atoms[1].end, _quote_string(f"{lib_name}:{fp_name}"))
        )
    else:
        anchor = fp_root.atoms[0].end if fp_root.atoms else fp_root.start + 1
        edits.append((anchor, anchor, " " + _quote_string(f"{lib_name}:{fp_name}")))

    layer_node = _child(fp_root, "layer")
    root_parts: List[str] = []
    if layer_node is not None:
        if len(layer_node.atoms) >= 2:
            edits.append(
                (layer_node.atoms[1].start, layer_node.atoms[1].end, _quote_string(layer))
            )
        else:
            edits.append((layer_node.end - 1, layer_node.end - 1, " " + _quote_string(layer)))
    else:
        root_parts.append(f"(layer {_quote_string(layer)})")

    at_node = _child(fp_root, "at")
    if at_node is not None:
        if len(at_node.atoms) >= 3:
            edits.append((at_node.atoms[1].start, at_node.atoms[1].end, _fmt_num(x)))
            edits.append((at_node.atoms[2].start, at_node.atoms[2].end, _fmt_num(y)))
        else:
            edits.append(
                (at_node.start, at_node.end, f"(at {_fmt_num(x)} {_fmt_num(y)})")
            )
    else:
        root_parts.append(f"(at {_fmt_num(x)} {_fmt_num(y)})")

    root_uuid = _child(fp_root, "uuid")
    if root_uuid is not None:
        if len(root_uuid.atoms) >= 2:
            edits.append(
                (
                    root_uuid.atoms[1].start,
                    root_uuid.atoms[1].end,
                    _quote_string(footprint_uuid),
                )
            )
        else:
            edits.append((root_uuid.end - 1, root_uuid.end - 1, " " + _quote_string(footprint_uuid)))
    else:
        root_parts.append(f"(uuid {_quote_string(footprint_uuid)})")

    if root_parts:
        if layer_node is not None:
            anchor = layer_node.end
        elif len(fp_root.atoms) >= 2:
            anchor = fp_root.atoms[1].end
        elif fp_root.atoms:
            anchor = fp_root.atoms[0].end
        else:
            anchor = fp_root.start + 1
        edits.append((anchor, anchor, " " + " ".join(root_parts)))

    # Reference / Value properties: update values, hide Reference.
    ref_prop = None
    value_prop = None
    for prop in _children(fp_root, "property"):
        name = _atom(prop, 1)
        if name == "Reference":
            ref_prop = prop
        elif name == "Value":
            value_prop = prop

    tail_parts: List[str] = []
    if ref_prop is not None:
        if len(ref_prop.atoms) >= 3:
            edits.append(
                (ref_prop.atoms[2].start, ref_prop.atoms[2].end, _quote_string(reference))
            )
        edits.extend(_hide_property_edits(ref_prop))
    else:
        tail_parts.append(
            f'(property "Reference" {_quote_string(reference)} (at 0 0 0) '
            f'(layer "F.SilkS") (hide yes) '
            f'(effects (font (size 1 1) (thickness 0.15))) '
            f'(uuid {_quote_string(str(uuid.uuid4()))}))'
        )
    if value_prop is not None:
        if len(value_prop.atoms) >= 3:
            edits.append(
                (value_prop.atoms[2].start, value_prop.atoms[2].end, _quote_string(value_name))
            )
    else:
        tail_parts.append(
            f'(property "Value" {_quote_string(value_name)} (at 0 1.95 0) '
            f'(layer "F.Fab") (effects (font (size 1 1) (thickness 0.15))) '
            f'(uuid {_quote_string(str(uuid.uuid4()))}))'
        )

    # Regenerate every child uuid; ensure property/fp_text nodes carry one.
    for node in _walk(fp_root):
        if node is fp_root or node is root_uuid:
            continue
        if node.head == "uuid":
            fresh = _quote_string(str(uuid.uuid4()))
            if len(node.atoms) >= 2:
                edits.append((node.atoms[1].start, node.atoms[1].end, fresh))
            else:
                edits.append((node.end - 1, node.end - 1, " " + fresh))
    for kid in fp_root.children:
        if kid.head in ("property", "fp_text") and _child(kid, "uuid") is None:
            edits.append(
                (kid.end - 1, kid.end - 1, f" (uuid {_quote_string(str(uuid.uuid4()))})")
            )

    # No net: strip any (net ...) inherited from a library pad.
    for pad in _children(fp_root, "pad"):
        for net_node in _children(pad, "net"):
            edits.append((net_node.start, net_node.end, ""))

    # Fiducials are SMD, excluded from BOM and pick-and-place.
    attr = _child(fp_root, "attr")
    desired_attr = "(attr smd exclude_from_pos_files exclude_from_bom)"
    if attr is not None:
        edits.append((attr.start, attr.end, desired_attr))
    else:
        tail_parts.append(desired_attr)

    if tail_parts:
        edits.append((fp_root.end - 1, fp_root.end - 1, " " + " ".join(tail_parts)))

    block = _apply_edits(lib_text, edits)
    try:
        sexpdata.loads(block)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"generated fiducial footprint does not parse: {exc}") from exc
    return block.strip()


def _load_fiducial_library(
    spec: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Return ``(lib_text, lib_name, fp_name, error_message)``."""
    lib_name, fp_name = _split_footprint_spec(spec)
    lib_dir, searched = _find_library_dir(lib_name)
    if lib_dir is None:
        return (
            None,
            lib_name,
            fp_name,
            f"Footprint library {lib_name}.pretty not found. Searched: "
            f"{', '.join(searched) if searched else '(no roots)'}. "
            "Set KICAD10_FOOTPRINT_DIR to the KiCad footprints directory "
            "(e.g. ~/.local/opt/AppDir/share/kicad/footprints).",
        )
    mod_path = lib_dir / f"{fp_name}.kicad_mod"
    if not mod_path.is_file():
        return (
            None,
            lib_name,
            fp_name,
            f"Footprint {fp_name}.kicad_mod not found in {lib_dir}",
        )
    try:
        with open(mod_path, "r", encoding="utf-8", newline="") as handle:
            return handle.read(), lib_name, fp_name, None
    except OSError as exc:
        return None, lib_name, fp_name, f"Could not read {mod_path}: {exc}"


def _normalize_positions(positions: Any) -> Tuple[Optional[List[Dict[str, float]]], Optional[str]]:
    if not isinstance(positions, list) or not positions:
        return None, "positions must be a non-empty array of {x, y} objects in mm"
    out: List[Dict[str, float]] = []
    for index, item in enumerate(positions):
        try:
            if isinstance(item, dict):
                x = float(item["x"])
                y = float(item["y"])
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                x = float(item[0])
                y = float(item[1])
            else:
                raise TypeError("expected dict or pair")
        except (KeyError, TypeError, ValueError, IndexError):
            return None, f"Invalid position at index {index}: expected {{x, y}} in mm"
        out.append({"x": x, "y": y})
    return out, None


def add_fiducials(
    board_path: Path,
    positions: Optional[List[Dict[str, float]]] = None,
    footprint: str = _DEFAULT_FOOTPRINT,
    layer: str = "F.Cu",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Add fiducial footprints to a saved board (explicit or auto corners)."""
    board_path = Path(board_path)
    locked = _lock_failure(board_path)
    if locked:
        return locked
    board_text, read_error = _read_board_text(board_path)
    if read_error:
        return read_error
    assert board_text is not None
    root, tree_error = _parse_board_tree(board_path, board_text)
    if tree_error:
        return tree_error
    assert root is not None

    try:
        board_sexp = q.parse_sexp(board_path)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Could not parse board {board_path}: {exc}", boardPath=str(board_path))

    fps = q.board_footprints(board_sexp)
    existing_fiducials = sorted(
        {
            fp["reference"]
            for fp in fps
            if _FID_REF_RE.match(fp["reference"] or "")
            or "fiducial" in (fp.get("lib_id") or "").lower()
        }
    )
    next_number = 1
    for fp in fps:
        match = _FID_REF_RE.match(fp["reference"] or "")
        if match:
            next_number = max(next_number, int(match.group(1)) + 1)

    auto_positions = False
    if positions is None:
        auto_positions = True
        outline = q.board_outline(board_sexp)
        if not outline.get("found") or not outline.get("bbox"):
            return _fail(
                "No Edge.Cuts outline found; cannot compute fiducial corner positions. "
                "Pass positions explicitly or add a board outline first.",
                boardPath=str(board_path),
            )
        min_x, min_y, max_x, max_y = outline["bbox"]
        inset = _FIDUCIAL_INSET_MM
        if (max_x - min_x) <= 2 * inset or (max_y - min_y) <= 2 * inset:
            return _fail(
                f"Board outline ({max_x - min_x:.2f} x {max_y - min_y:.2f} mm) is too small "
                f"for a {inset} mm fiducial inset; pass positions explicitly.",
                boardPath=str(board_path),
                bbox=outline["bbox"],
            )
        positions = [
            {"x": round(min_x + inset, 4), "y": round(min_y + inset, 4)},
            {"x": round(max_x - inset, 4), "y": round(min_y + inset, 4)},
            {"x": round(min_x + inset, 4), "y": round(max_y - inset, 4)},
        ]
    normalized, pos_error = _normalize_positions(positions)
    if pos_error:
        return _fail(pos_error, boardPath=str(board_path))
    assert normalized is not None

    lib_text, lib_name, fp_name, lib_error = _load_fiducial_library(footprint)
    if lib_error:
        return _fail(lib_error, boardPath=str(board_path))

    fixtures: List[Dict[str, Any]] = []
    blocks: List[str] = []
    for index, pos in enumerate(normalized):
        reference = f"FID{next_number + index}"
        fid_uuid = str(uuid.uuid4())
        block = _build_fiducial_block(
            lib_text or "",
            lib_name or _DEFAULT_FIDUCIAL_LIB,
            fp_name or _DEFAULT_FOOTPRINT,
            reference,
            fp_name or _DEFAULT_FOOTPRINT,
            pos["x"],
            pos["y"],
            str(layer),
            fid_uuid,
        )
        blocks.append(block)
        fixtures.append(
            {
                "reference": reference,
                "x": pos["x"],
                "y": pos["y"],
                "footprint": f"{lib_name}:{fp_name}",
                "layer": str(layer),
                "uuid": fid_uuid,
            }
        )

    indented = "\n".join(
        "  " + line for block in blocks for line in block.splitlines()
    )
    insert_at = root.end - 1
    new_text = board_text[:insert_at] + "\n" + indented + "\n" + board_text[insert_at:]

    error = _commit_board_text(board_path, new_text, bool(dry_run))
    if error:
        return _fail(
            f"Generated board failed validation; original left unchanged: {error}",
            boardPath=str(board_path),
        )

    note = (
        "Embeds the named footprint from the installed KiCad library with fresh UUIDs, "
        "Reference hidden, Value set to the footprint name, attr smd "
        "exclude_from_pos_files exclude_from_bom, and no net. "
    )
    if auto_positions:
        note += (
            f"Auto positions are 3 distinct corners inset {_FIDUCIAL_INSET_MM} mm from the "
            "Edge.Cuts bounding box (top-left, top-right, bottom-left in KiCad x-right/y-down "
            "coordinates); review against keepouts/placement. "
        )
    if existing_fiducials:
        note += (
            f"Existing fiducials detected ({', '.join(existing_fiducials)}); new FID numbers "
            "were still assigned — this call is additive, not idempotent. Pass explicit "
            "positions or check the board before adding again. "
        )
    if str(layer) != "F.Cu":
        note += "layer only sets the footprint layer token; pads/graphics are not flipped. "
    note += "DRC remains authoritative."

    return {
        "success": True,
        "boardPath": str(board_path),
        "dryRun": bool(dry_run),
        "written": bool(not dry_run),
        "fixtures": fixtures,
        "count": len(fixtures),
        "existing_fiducials": existing_fiducials,
        "coverage": {
            "footprint_library": f"{lib_name}.pretty/{fp_name}.kicad_mod",
            "footprint_roots": [str(p) for p in _footprint_search_roots()],
            "layer": str(layer),
            "note": note,
        },
    }


# ---------------------------------------------------------------------------
# 2. Mirror back-side text
# ---------------------------------------------------------------------------


def _layer_of(node: _Node) -> Optional[str]:
    layer = _child(node, "layer")
    if layer is None or len(layer.atoms) < 2:
        return None
    return layer.atoms[1].value


def _at_xy(node: _Node) -> Optional[List[float]]:
    at = _child(node, "at")
    if at is None or len(at.atoms) < 3:
        return None
    x, y = _num(at.atoms[1].value), _num(at.atoms[2].value)
    if x is None or y is None:
        return None
    return [x, y]


def _text_value(node: _Node, kind: str) -> str:
    if kind == "property" and len(node.atoms) >= 3:
        return node.atoms[2].value
    for tok in reversed(node.atoms[1:]):
        if tok.kind == "str":
            return tok.value
    return node.atoms[-1].value if node.atoms else ""


def mirror_back_side_text(board_path: Path, dry_run: bool = False) -> Dict[str, Any]:
    """Add ``mirror`` to effects/justify of back-layer text lacking it."""
    board_path = Path(board_path)
    locked = _lock_failure(board_path)
    if locked:
        return locked
    board_text, read_error = _read_board_text(board_path)
    if read_error:
        return read_error
    assert board_text is not None
    root, tree_error = _parse_board_tree(board_path, board_text)
    if tree_error:
        return tree_error
    assert root is not None

    edits: List[Tuple[int, int, str]] = []
    changed: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    seen_back = 0
    seen_front = 0

    candidates: List[Tuple[_Node, str, Optional[str], Optional[str]]] = []
    for node in root.children:
        if node.head == "gr_text":
            candidates.append((node, "gr_text", None, None))
        elif node.head == "footprint":
            ref = None
            for prop in _children(node, "property"):
                if _atom(prop, 1) == "Reference":
                    ref = _atom(prop, 2)
                    break
            for child in node.children:
                if child.head in ("fp_text", "property"):
                    field = _atom(child, 1) if child.head == "property" else None
                    candidates.append((child, child.head, ref, field))

    for node, kind, reference, field in candidates:
        layer = _layer_of(node)
        if not layer:
            continue
        if layer not in _BACK_TEXT_LAYERS:
            if layer.startswith("F."):
                seen_front += 1
            continue
        seen_back += 1
        effects = _child(node, "effects")
        justify = _child(effects, "justify") if effects is not None else None
        already_mirrored = justify is not None and any(
            tok.kind == "atom" and tok.value == "mirror" for tok in justify.atoms[1:]
        )
        text_value = _text_value(node, kind)
        if already_mirrored:
            skipped.append(
                {
                    "kind": kind,
                    "layer": layer,
                    "text": text_value,
                    "reason": "already_mirrored",
                    **({"reference": reference} if reference else {}),
                    **({"field": field} if field else {}),
                }
            )
            continue
        if justify is not None:
            edits.append((justify.end - 1, justify.end - 1, " mirror"))
            action = "added_mirror"
        elif effects is not None:
            edits.append((effects.end - 1, effects.end - 1, " (justify mirror)"))
            action = "added_justify"
        else:
            edits.append(
                (node.end - 1, node.end - 1, " (effects (justify mirror))")
            )
            action = "added_effects"
        entry: Dict[str, Any] = {
            "kind": kind,
            "layer": layer,
            "text": text_value,
            "action": action,
        }
        at = _at_xy(node)
        if at is not None:
            entry["at"] = at
        if reference:
            entry["reference"] = reference
        if field:
            entry["field"] = field
        changed.append(entry)

    if edits:
        try:
            new_text = _apply_edits(board_text, edits)
        except ValueError as exc:
            return _fail(f"Internal edit error: {exc}", boardPath=str(board_path))
        error = _commit_board_text(board_path, new_text, bool(dry_run))
        if error:
            return _fail(
                f"Edited board failed validation; original left unchanged: {error}",
                boardPath=str(board_path),
            )

    return {
        "success": True,
        "boardPath": str(board_path),
        "dryRun": bool(dry_run),
        "written": bool(not dry_run and changed),
        "changed": changed,
        "skipped": skipped,
        "count": len(changed),
        "coverage": {
            "back_layers": list(_BACK_TEXT_LAYERS),
            "back_layer_texts": seen_back,
            "front_layer_texts_ignored": seen_front,
            "note": (
                "Adds 'mirror' to the existing (justify ...) inside (effects ...), or "
                "creates (justify mirror)/(effects (justify mirror)) when missing, on "
                "top-level gr_text and footprint fp_text/property nodes whose layer is "
                "B.Cu, B.SilkS, B.Mask or B.Fab. Front-side text is untouched; text "
                "already carrying mirror is skipped. This changes visual mirroring only — "
                "re-run DRC (nonmirrored_text_on_back_layer) to confirm the warning clears. "
                "gr_text_box and other text-like items are not covered."
            ),
        },
    }


# ---------------------------------------------------------------------------
# 3. Auto-place footprint silkscreen text on pads
# ---------------------------------------------------------------------------


def _rotate(dx: float, dy: float, angle_deg: float) -> Tuple[float, float]:
    """KiCad board transform (y down): positive footprint rotation CCW visually."""
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    return dx * cos_a + dy * sin_a, -dx * sin_a + dy * cos_a


def _rotate_inverse(dx: float, dy: float, angle_deg: float) -> Tuple[float, float]:
    rad = math.radians(angle_deg)
    cos_a, sin_a = math.cos(rad), math.sin(rad)
    return dx * cos_a - dy * sin_a, dx * sin_a + dy * cos_a


def _pad_rect_aabb(
    center_x: float, center_y: float, width: float, height: float, angle_deg: float
) -> Tuple[float, float, float, float]:
    """Axis-aligned bbox of a pad rectangle at ``angle_deg`` (stored pad angle)."""
    rad = math.radians(angle_deg)
    cos_a, sin_a = abs(math.cos(rad)), abs(math.sin(rad))
    half_w = (width * cos_a + height * sin_a) / 2.0
    half_h = (width * sin_a + height * cos_a) / 2.0
    return (
        center_x - half_w,
        center_y - half_h,
        center_x + half_w,
        center_y + half_h,
    )


def _collect_pads(fp_node: _Node, fp_ref: str) -> Tuple[List[Dict[str, Any]], Optional[List[float]]]:
    """Absolute pad boxes and the footprint's absolute pad/courtyard bbox."""
    at = _child(fp_node, "at")
    if at is None or len(at.atoms) < 3:
        return [], None
    fp_x, fp_y = _num(at.atoms[1].value), _num(at.atoms[2].value)
    if fp_x is None or fp_y is None:
        return [], None
    fp_rot = _num(at.atoms[3].value) if len(at.atoms) >= 4 else 0.0
    if fp_rot is None:
        fp_rot = 0.0

    pads: List[Dict[str, Any]] = []
    bbox: Optional[List[float]] = None

    def include(box: Tuple[float, float, float, float]) -> None:
        nonlocal bbox
        if bbox is None:
            bbox = [box[0], box[1], box[2], box[3]]
        else:
            bbox = [
                min(bbox[0], box[0]),
                min(bbox[1], box[1]),
                max(bbox[2], box[2]),
                max(bbox[3], box[3]),
            ]

    for pad in _children(fp_node, "pad"):
        pad_at = _child(pad, "at")
        size = _child(pad, "size")
        if pad_at is None or len(pad_at.atoms) < 3 or size is None or len(size.atoms) < 3:
            continue
        local_x = _num(pad_at.atoms[1].value)
        local_y = _num(pad_at.atoms[2].value)
        width = _num(size.atoms[1].value)
        height = _num(size.atoms[2].value)
        if None in (local_x, local_y, width, height):
            continue
        pad_angle = _num(pad_at.atoms[3].value) if len(pad_at.atoms) >= 4 else 0.0
        if pad_angle is None:
            pad_angle = 0.0
        dx, dy = _rotate(local_x or 0.0, local_y or 0.0, fp_rot)
        cx, cy = fp_x + dx, fp_y + dy
        box = _pad_rect_aabb(cx, cy, width or 0.0, height or 0.0, pad_angle)
        pads.append(
            {
                "footprint": fp_ref,
                "number": _atom(pad, 1) or "",
                "bbox": box,
            }
        )
        include(box)

    # Courtyard graphics (fp_poly/fp_rect) are footprint-local; rotate points.
    for poly in _children(fp_node, "fp_poly"):
        layer = _layer_of(poly) or ""
        if layer not in ("F.CrtYd", "B.CrtYd"):
            continue
        pts_node = _child(poly, "pts")
        for xy in _children(pts_node, "xy"):
            if len(xy.atoms) < 3:
                continue
            lx, ly = _num(xy.atoms[1].value), _num(xy.atoms[2].value)
            if lx is None or ly is None:
                continue
            dx, dy = _rotate(lx, ly, fp_rot)
            px, py = fp_x + dx, fp_y + dy
            include((px, py, px, py))
    for rect in _children(fp_node, "fp_rect"):
        layer = _layer_of(rect) or ""
        if layer not in ("F.CrtYd", "B.CrtYd"):
            continue
        start = _child(rect, "start")
        end = _child(rect, "end")
        if (
            start is None
            or end is None
            or len(start.atoms) < 3
            or len(end.atoms) < 3
        ):
            continue
        sx, sy = _num(start.atoms[1].value), _num(start.atoms[2].value)
        ex, ey = _num(end.atoms[1].value), _num(end.atoms[2].value)
        if None in (sx, sy, ex, ey):
            continue
        for lx, ly in ((sx, sy), (ex, sy), (ex, ey), (sx, ey)):
            dx, dy = _rotate(lx or 0.0, ly or 0.0, fp_rot)
            px, py = fp_x + dx, fp_y + dy
            include((px, py, px, py))

    return pads, bbox


def _collides(
    x: float,
    y: float,
    pads: List[Dict[str, Any]],
    clearance_mm: float,
    footprint: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    for pad in pads:
        if footprint is not None and pad["footprint"] != footprint:
            continue
        min_x, min_y, max_x, max_y = pad["bbox"]
        if (
            abs(x - (min_x + max_x) / 2.0) <= (max_x - min_x) / 2.0 + clearance_mm
            and abs(y - (min_y + max_y) / 2.0) <= (max_y - min_y) / 2.0 + clearance_mm
        ):
            return pad
    return None


def _candidate_anchors(bbox: List[float], margin: float) -> List[Tuple[float, float]]:
    min_x, min_y, max_x, max_y = bbox
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0
    return [
        (cx, min_y - margin),  # above
        (cx, max_y + margin),  # below
        (min_x - margin, cy),  # left
        (max_x + margin, cy),  # right
    ]


def auto_place_footprint_texts(
    board_path: Path, clearance_mm: float = 0.25, dry_run: bool = False
) -> Dict[str, Any]:
    """Move Reference/Value silk text anchors off pads to a nearby clear anchor."""
    board_path = Path(board_path)
    locked = _lock_failure(board_path)
    if locked:
        return locked
    board_text, read_error = _read_board_text(board_path)
    if read_error:
        return read_error
    assert board_text is not None
    root, tree_error = _parse_board_tree(board_path, board_text)
    if tree_error:
        return tree_error
    assert root is not None

    try:
        board_sexp = q.parse_sexp(board_path)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Could not parse board {board_path}: {exc}", boardPath=str(board_path))
    outline = q.board_outline(board_sexp)
    outline_bbox = outline.get("bbox") if outline.get("found") else None
    clearance = float(clearance_mm)

    # First pass: all pads (absolute boxes) and per-footprint geometry.
    fp_info: Dict[int, Dict[str, Any]] = {}
    all_pads: List[Dict[str, Any]] = []
    fp_nodes = [n for n in root.children if n.head == "footprint"]
    for fp_node in fp_nodes:
        ref = ""
        for prop in _children(fp_node, "property"):
            if _atom(prop, 1) == "Reference":
                ref = _atom(prop, 2) or ""
                break
        pads, bbox = _collect_pads(fp_node, ref)
        fp_info[id(fp_node)] = {"ref": ref, "pads": pads, "bbox": bbox, "node": fp_node}
        all_pads.extend(pads)

    moved: List[Dict[str, Any]] = []
    unresolved: List[Dict[str, Any]] = []
    edits: List[Tuple[int, int, str]] = []
    texts_checked = 0

    for fp_node in fp_nodes:
        info = fp_info[id(fp_node)]
        ref = info["ref"]
        fp_bbox = info["bbox"]
        at_node = _child(fp_node, "at")
        if at_node is None or len(at_node.atoms) < 3:
            continue
        fp_x = _num(at_node.atoms[1].value)
        fp_y = _num(at_node.atoms[2].value)
        if fp_x is None or fp_y is None:
            continue
        fp_rot = _num(at_node.atoms[3].value) if len(at_node.atoms) >= 4 else 0.0
        if fp_rot is None:
            fp_rot = 0.0

        text_nodes: List[Tuple[_Node, str, str]] = []
        for prop in _children(fp_node, "property"):
            field = _atom(prop, 1)
            if field in ("Reference", "Value"):
                text_nodes.append((prop, field, "property"))
        for fp_text in _children(fp_node, "fp_text"):
            kind = (_atom(fp_text, 1) or "").lower()
            if kind in ("reference", "value"):
                text_nodes.append((fp_text, kind.capitalize(), "fp_text"))

        for text_node, field, kind in text_nodes:
            layer = _layer_of(text_node)
            if not layer or not layer.endswith(_SILK_SUFFIX):
                continue
            text_at = _child(text_node, "at")
            if text_at is None or len(text_at.atoms) < 3:
                continue
            local_x = _num(text_at.atoms[1].value)
            local_y = _num(text_at.atoms[2].value)
            if local_x is None or local_y is None:
                continue
            texts_checked += 1
            dx, dy = _rotate(local_x, local_y, fp_rot)
            abs_x, abs_y = fp_x + dx, fp_y + dy

            hit = _collides(abs_x, abs_y, all_pads, clearance)
            if hit is None:
                continue

            base_entry: Dict[str, Any] = {
                "reference": ref,
                "field": field,
                "from": [round(abs_x, 4), round(abs_y, 4)],
                "kind": kind,
                "layer": layer,
            }
            if fp_bbox is None:
                unresolved.append(
                    {
                        **base_entry,
                        "reason": "no_footprint_bbox",
                        "detail": "Footprint has no pads or courtyard to derive a bounding box.",
                    }
                )
                continue

            margin = clearance + 0.3
            chosen: Optional[Tuple[float, float]] = None
            for cand_x, cand_y in _candidate_anchors(fp_bbox, margin):
                if outline_bbox is not None:
                    if not (
                        outline_bbox[0] <= cand_x <= outline_bbox[2]
                        and outline_bbox[1] <= cand_y <= outline_bbox[3]
                    ):
                        continue
                if _collides(cand_x, cand_y, all_pads, clearance) is not None:
                    continue
                chosen = (cand_x, cand_y)
                break

            if chosen is None:
                unresolved.append(
                    {
                        **base_entry,
                        "reason": "no_clear_candidate",
                        "detail": (
                            "None of the above/below/left/right candidates was both inside "
                            "the board outline bbox and clear of every pad."
                        ),
                    }
                )
                continue

            cand_x, cand_y = chosen
            local_dx, local_dy = _rotate_inverse(cand_x - fp_x, cand_y - fp_y, fp_rot)
            new_local_x = round(local_dx, 4)
            new_local_y = round(local_dy, 4)
            edits.append(
                (text_at.atoms[1].start, text_at.atoms[1].end, _fmt_num(new_local_x))
            )
            edits.append(
                (text_at.atoms[2].start, text_at.atoms[2].end, _fmt_num(new_local_y))
            )
            angle_kept = text_at.atoms[3].value if len(text_at.atoms) >= 4 else None
            moved.append(
                {
                    **base_entry,
                    "to": [round(cand_x, 4), round(cand_y, 4)],
                    "to_local": [new_local_x, new_local_y],
                    "from_local": [local_x, local_y],
                    "footprint_rotation": fp_rot,
                    **({"angle_kept": angle_kept} if angle_kept is not None else {}),
                }
            )

    if edits:
        try:
            new_text = _apply_edits(board_text, edits)
        except ValueError as exc:
            return _fail(f"Internal edit error: {exc}", boardPath=str(board_path))
        error = _commit_board_text(board_path, new_text, bool(dry_run))
        if error:
            return _fail(
                f"Edited board failed validation; original left unchanged: {error}",
                boardPath=str(board_path),
            )

    return {
        "success": True,
        "boardPath": str(board_path),
        "dryRun": bool(dry_run),
        "written": bool(not dry_run and moved),
        "moved": moved,
        "unresolved": unresolved,
        "count": len(moved),
        "coverage": {
            "clearance_mm": clearance,
            "candidate_margin_mm": clearance + 0.3,
            "footprints_scanned": len(fp_nodes),
            "texts_checked": texts_checked,
            "pads_checked": len(all_pads),
            "outline_bbox": outline_bbox,
            "note": (
                "Heuristic: inspects Reference/Value properties and fp_text reference/value "
                "on *.SilkS only. Collision is an anchor-point test against every pad on the "
                "board (same as audit_silkscreen); text extents are not measured. Candidate "
                "anchors are tried in order above, below, left, right of the footprint's "
                "pad/courtyard bounding box at clearance+0.3 mm; the first candidate inside "
                "the Edge.Cuts bbox (when known) and clear of all pads wins. Text anchors and "
                "pad centers are transformed by the footprint rotation; new local (at) values "
                "use the inverse rotation and keep the stored angle. Multiple moved fields on "
                "one footprint may land on the same candidate; footprints with no pads or "
                "courtyard are unresolved rather than guessed. DRC remains authoritative."
            ),
        },
    }
