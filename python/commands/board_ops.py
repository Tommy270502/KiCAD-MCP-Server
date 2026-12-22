"""Saved-board copper geometry maintenance and inventory helpers.

Pure, file-based editing/analysis of ``.kicad_pcb`` S-expressions (no
``pcbnew`` import).  Mutating helpers rewrite the saved board file directly
with balanced-parenthesis scanning on the raw text so every unrelated byte
(and all formatting) is preserved:

* :func:`ripup_net` — remove segment/via nodes on a net
* :func:`resize_net_traces` — rewrite ``(width ...)`` inside matching segments
* :func:`remove_zone` — remove matching top-level zone nodes
* :func:`route_polyline` — insert straight segment nodes between points
* :func:`board_inventory` — read-only compact inventory of the saved board

Safety rules shared by the mutating helpers:

* Refuse when any ``*.lck`` file exists in the board's directory (the project
  is probably open in KiCad and could overwrite the file).
* ``dry_run=True`` computes and reports the change without writing anything.
* Before replacing the file, the candidate text is written to a temporary
  file in the same directory and re-parsed with
  :func:`commands.quality.parse_sexp`; only then is it moved over the board
  with ``os.replace`` (atomic write).

Net references on segment/via/zone nodes may be numeric codes resolved
through the top-level ``(net N "name")`` declarations, or plain
``(net "name")`` references.  Zones may carry ``(net_name "...")`` and/or
``(layer "...")`` / ``(layers "..." "...")`` in any child order.
"""

from __future__ import annotations

import math
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

import sexpdata

from commands import quality as q

MAX_WIDTH_MM = 20.0
NET_LIST_CAP = 50


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


# ---------------------------------------------------------------------------
# Raw S-expression scanning (balanced parentheses, string aware)
# ---------------------------------------------------------------------------


class _Node(NamedTuple):
    head: str
    start: int
    end: int


def _scan_top_level(text: str) -> Tuple[List[_Node], int, int]:
    """Return direct children spans of the root S-expression, plus root bounds.

    Scans raw text char by char, ignoring parentheses inside quoted strings
    (with backslash escapes).  Each returned span is ``[start, end)`` covering
    the child's opening through closing parenthesis.
    """
    n = len(text)
    i = 0
    while i < n and text[i].isspace():
        i += 1
    if i >= n or text[i] != "(":
        raise ValueError("Not an S-expression: expected '(' at the start of the file")
    root_start = i
    depth = 0
    in_string = False
    escaped = False
    child_start: Optional[int] = None
    child_head = ""
    nodes: List[_Node] = []
    root_end = -1
    while i < n:
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 2:
                child_start = i
                j = i + 1
                while j < n and text[j].isspace():
                    j += 1
                k = j
                while k < n and not text[k].isspace() and text[k] not in "()":
                    k += 1
                child_head = text[j:k]
        elif ch == ")":
            if depth == 2 and child_start is not None:
                nodes.append(_Node(child_head, child_start, i + 1))
                child_start = None
                child_head = ""
            depth -= 1
            if depth == 0:
                root_end = i
                break
            if depth < 0:
                raise ValueError("Unbalanced parentheses in S-expression (extra ')')")
        i += 1
    if depth != 0:
        raise ValueError("Unbalanced parentheses in S-expression (missing ')')")
    return nodes, root_start, root_end


def _parse_node(node_text: str) -> Any:
    return sexpdata.loads(node_text)


def _splice(text: str, edits: List[Tuple[int, int, str]]) -> str:
    """Apply non-overlapping ``(start, end, replacement)`` edits to raw text."""
    if not edits:
        return text
    ordered = sorted(edits, key=lambda item: item[0])
    parts: List[str] = []
    cursor = 0
    for start, end, replacement in ordered:
        if start < cursor:
            raise ValueError("overlapping edits")
        parts.append(text[cursor:start])
        parts.append(replacement)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _escape_sexp_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _fmt(value: float) -> str:
    """Compact decimal formatting for mm coordinates and widths."""
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(f"Cannot format non-finite number: {value}")
    if value == 0:
        return "0"
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        # Preserve tiny non-zero values instead of rounding them away.
        text = f"{value:.12g}"
    return text


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _sorted_hist(hist: Dict[str, int]) -> Dict[str, int]:
    def key(item: Tuple[str, int]) -> Tuple[int, float, str]:
        name = item[0]
        try:
            return (0, float(name), name)
        except ValueError:
            return (1, 0.0, name)

    return dict(sorted(hist.items(), key=key))


# ---------------------------------------------------------------------------
# Board access, net table and net references
# ---------------------------------------------------------------------------


def _read_board_text(board_path: Path) -> Tuple[Optional[str], Optional[str]]:
    board_path = Path(board_path)
    if not board_path.is_file():
        return None, f"Board not found: {board_path}"
    try:
        return board_path.read_bytes().decode("utf-8"), None
    except OSError as exc:
        return None, f"Cannot read board {board_path}: {exc}"
    except UnicodeDecodeError as exc:
        return None, f"Board file is not valid UTF-8: {board_path} ({exc})"


def _lock_refusal(board_path: Path) -> Optional[Dict[str, Any]]:
    locks = q.find_lock_files(Path(board_path).parent)
    if not locks:
        return None
    return _fail(
        f"KiCad lock file(s) present in {Path(board_path).parent}, refusing to edit the "
        f"saved board while the project may be open: {locks}",
        lock_files=locks,
    )


def _write_verified(board_path: Path, new_text: str) -> Optional[str]:
    """Verify the candidate parses, then atomically replace the board file."""
    board_path = Path(board_path)
    try:
        original_mode = stat.S_IMODE(board_path.stat().st_mode)
    except OSError:
        original_mode = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(board_path.parent), prefix=f".{board_path.name}.", suffix=".tmp"
        )
    except OSError as exc:
        return f"Failed to create temporary file in {board_path.parent}: {exc}"
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(new_text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        try:
            q.parse_sexp(tmp_path)
        except Exception as exc:  # noqa: BLE001 - report any parse failure
            return f"Refusing to write: resulting board S-expression failed to parse: {exc}"
        if original_mode is not None:
            try:
                os.chmod(tmp_path, original_mode)
            except OSError:
                pass
        os.replace(tmp_path, board_path)
        return None
    except OSError as exc:
        return f"Failed to write {board_path}: {exc}"
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _nets_in_use(board: Any) -> Set[str]:
    """Names of the nets that pads, tracks, vias and zones name themselves."""
    items = [n for tag in ("segment", "arc", "via", "zone") for n in q.top_level(board, tag)]
    for footprint in q.top_level(board, "footprint"):
        items += q.children(footprint, "pad")
    return {name for name in (_net_ref(item)[1] for item in items) if name}


def _net_table(board: Any) -> Tuple[Dict[int, str], Dict[str, Optional[int]]]:
    """Build code->name and name->code maps from top-level ``(net ...)`` entries.

    KiCad 10 writes no such entries: every item names its net itself, so the
    names come from the items and have no code.
    """
    code_to_name: Dict[int, str] = {}
    name_to_code: Dict[str, Optional[int]] = {}
    for decl in q.top_level(board, "net"):
        code: Optional[int] = None
        name = ""
        for item in decl[1:]:
            if isinstance(item, bool):
                continue
            if isinstance(item, (int, float)) and code is None:
                if float(item).is_integer():
                    code = int(item)
            elif isinstance(item, str):
                name = str(item)
        if code is not None:
            code_to_name[code] = name
        if name:
            name_to_code[name] = code
    if not code_to_name:
        for name in _nets_in_use(board):
            name_to_code.setdefault(name, None)
    return code_to_name, name_to_code


def _net_ref(node: Any) -> Tuple[Optional[int], str]:
    """Return ``(net_code, net_name)`` from a node's ``(net ...)`` child."""
    net_node = q.child(node, "net")
    if not isinstance(net_node, list) or len(net_node) < 2:
        return None, ""
    code: Optional[int] = None
    name = ""
    for item in net_node[1:]:
        if isinstance(item, bool):
            continue
        if isinstance(item, (int, float)) and code is None:
            if float(item).is_integer():
                code = int(item)
        elif isinstance(item, str):
            name = str(item)
    return code, name


def _resolve_net(
    requested: Any, name_to_code: Dict[str, Optional[int]]
) -> Tuple[Optional[int], Optional[str]]:
    """The net's number (None on a KiCad 10 board, which has names only) and what is wrong."""
    if not isinstance(requested, str) or not requested.strip():
        return None, "net must be a non-empty net name"
    if requested not in name_to_code:
        return None, f"Unknown net '{requested}': the board has no net of that name"
    return name_to_code[requested], None


def _node_on_net(
    node_code: Optional[int], node_name: str, resolved_code: Optional[int], requested_name: str
) -> bool:
    if node_code is not None:
        return node_code == resolved_code
    if node_name:
        return node_name == requested_name
    return False


def _validate_layers(layers: Any) -> Tuple[Optional[set], Optional[str]]:
    if layers is None:
        return None, None
    if isinstance(layers, str) or not isinstance(layers, (list, tuple)) or len(layers) == 0:
        return None, "layers must be a non-empty array of layer names"
    out = set()
    for item in layers:
        if not isinstance(item, str) or not item.strip():
            return None, "layers must contain only non-empty layer name strings"
        out.add(item)
    return out, None


def _validate_width(width_mm: Any, name: str = "widthMm") -> Tuple[Optional[float], Optional[str]]:
    if isinstance(width_mm, bool) or not isinstance(width_mm, (int, float)):
        return None, f"{name} must be a finite number > 0"
    width = float(width_mm)
    if not math.isfinite(width) or width <= 0:
        return None, f"{name} must be a finite number > 0"
    if width > MAX_WIDTH_MM:
        return None, f"{name} must be <= {MAX_WIDTH_MM:g} mm (got {width:g})"
    return width, None


def _node_layer(node: Any) -> str:
    layer = q.atom(node, "layer", 1)
    return str(layer) if isinstance(layer, str) else ""


def _via_layers(via: Any) -> List[str]:
    node = q.child(via, "layers")
    out: List[str] = []
    if isinstance(node, list):
        for item in node[1:]:
            if isinstance(item, str):
                out.append(str(item))
    return out


# ---------------------------------------------------------------------------
# Zone helpers (generic: no assumption about child order)
# ---------------------------------------------------------------------------


def _zone_net_name(zone: Any, code_to_name: Dict[int, str]) -> str:
    name_node = q.child(zone, "net_name")
    if isinstance(name_node, list) and len(name_node) > 1 and isinstance(name_node[1], str):
        if str(name_node[1]):
            return str(name_node[1])
    code, name = _net_ref(zone)
    if name:
        return name
    if code is not None:
        return code_to_name.get(code, f"<net {code}>")
    return ""


def _zone_layers(zone: Any) -> List[str]:
    layers: List[str] = []
    for tag in ("layers", "layer"):
        node = q.child(zone, tag)
        if isinstance(node, list):
            for item in node[1:]:
                if isinstance(item, str):
                    value = str(item)
                    if value not in layers:
                        layers.append(value)
    return layers


def _zone_bbox(zone: Any) -> Optional[List[float]]:
    xs: List[float] = []
    ys: List[float] = []

    def visit(node: Any) -> None:
        if not isinstance(node, list):
            return
        if q.head(node) == "xy":
            if len(node) >= 3:
                x, y = _num(node[1]), _num(node[2])
                if x is not None and y is not None:
                    xs.append(x)
                    ys.append(y)
            return
        for item in node:
            if isinstance(item, list):
                visit(item)

    visit(zone)
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def _polygon_area(points: List[List[float]]) -> float:
    total = 0.0
    count = len(points)
    for i in range(count):
        x1, y1 = points[i][:2]
        x2, y2 = points[(i + 1) % count][:2]
        total += x1 * y2 - x2 * y1
    return total / 2.0


# ---------------------------------------------------------------------------
# Mutating operations
# ---------------------------------------------------------------------------


def ripup_net(
    board_path: Path,
    net: Any,
    include_vias: bool = True,
    layers: Any = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Remove segments (optionally layer-filtered) and, optionally, vias on a net."""
    board_path = Path(board_path)
    refusal = _lock_refusal(board_path)
    if refusal:
        return refusal
    text, error = _read_board_text(board_path)
    if error or text is None:
        return _fail(error or "Board could not be read")
    try:
        board = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Board is not a valid S-expression: {exc}")
    code_to_name, name_to_code = _net_table(board)
    code, error = _resolve_net(net, name_to_code)
    if error:
        return _fail(error)
    layer_filter, error = _validate_layers(layers)
    if error:
        return _fail(error)
    try:
        nodes, _, _ = _scan_top_level(text)
    except ValueError as exc:
        return _fail(str(exc))

    removed_spans: List[Tuple[int, int]] = []
    removed_segments = 0
    removed_vias = 0
    length_by_layer: Dict[str, float] = {}
    layer_set = set()
    for node_info in nodes:
        if node_info.head not in ("segment", "via"):
            continue
        if node_info.head == "via" and not include_vias:
            continue
        try:
            parsed = _parse_node(text[node_info.start : node_info.end])
        except Exception:  # noqa: BLE001 - skip unparseable node, leave untouched
            continue
        node_code, node_name = _net_ref(parsed)
        if not _node_on_net(node_code, node_name, code, str(net)):
            continue
        if node_info.head == "segment":
            layer = _node_layer(parsed)
            if layer_filter is not None and layer not in layer_filter:
                continue
            start = q.coords(parsed, "start")
            end = q.coords(parsed, "end")
            length = (
                math.hypot(end[0] - start[0], end[1] - start[1]) if start and end else 0.0
            )
            length_by_layer[layer] = length_by_layer.get(layer, 0.0) + length
            if layer:
                layer_set.add(layer)
            removed_segments += 1
        else:
            removed_vias += 1
            for via_layer in _via_layers(parsed):
                layer_set.add(via_layer)
        removed_spans.append((node_info.start, node_info.end))

    result: Dict[str, Any] = {
        "success": True,
        "boardPath": str(board_path),
        "net": net,
        "netCode": code,
        "removed_segments": removed_segments,
        "removed_vias": removed_vias,
        "length_mm_by_layer": {
            layer: round(length, 4) for layer, length in sorted(length_by_layer.items())
        },
        "layers": sorted(layer_set),
        "dryRun": bool(dry_run),
        "written": False,
    }
    if not removed_spans:
        result["note"] = (
            f"No segments or vias on net '{net}' matched the request; board unchanged."
        )
        return result
    new_text = _splice(text, [(start, end, "") for start, end in removed_spans])
    try:
        sexpdata.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Refusing: resulting board S-expression failed to parse: {exc}")
    if dry_run:
        result["note"] = (
            f"Dry run: would remove {removed_segments} segment(s) and "
            f"{removed_vias} via(s); no file written."
        )
        return result
    error = _write_verified(board_path, new_text)
    if error:
        return _fail(error)
    result["written"] = True
    return result


def _replace_width_in_segment(node_text: str, width: float) -> str:
    children, _, _ = _scan_top_level(node_text)
    for child in children:
        if child.head != "width":
            continue
        original = node_text[child.start : child.end]
        replacement = re.sub(
            r"^\(\s*width\s+([^\s()]+)",
            lambda match: match.group(0)[: match.start(1) - match.start(0)] + _fmt(width),
            original,
            count=1,
        )
        if replacement != original:
            return node_text[: child.start] + replacement + node_text[child.end :]
        return node_text
    return node_text


def resize_net_traces(
    board_path: Path,
    net: Any,
    width_mm: Any,
    layers: Any = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Rewrite ``(width ...)`` inside matching segment nodes only."""
    board_path = Path(board_path)
    refusal = _lock_refusal(board_path)
    if refusal:
        return refusal
    width, error = _validate_width(width_mm, "widthMm")
    if error or width is None:
        return _fail(error or "Invalid widthMm")
    text, error = _read_board_text(board_path)
    if error or text is None:
        return _fail(error or "Board could not be read")
    try:
        board = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Board is not a valid S-expression: {exc}")
    _, name_to_code = _net_table(board)
    code, error = _resolve_net(net, name_to_code)
    if error:
        return _fail(error)
    layer_filter, error = _validate_layers(layers)
    if error:
        return _fail(error)
    try:
        nodes, _, _ = _scan_top_level(text)
    except ValueError as exc:
        return _fail(str(exc))

    histogram: Dict[str, int] = {}
    edits: List[Tuple[int, int, str]] = []
    matched = 0
    changed = 0
    for node_info in nodes:
        if node_info.head != "segment":
            continue
        node_text = text[node_info.start : node_info.end]
        try:
            parsed = _parse_node(node_text)
        except Exception:  # noqa: BLE001
            continue
        node_code, node_name = _net_ref(parsed)
        if not _node_on_net(node_code, node_name, code, str(net)):
            continue
        if layer_filter is not None and _node_layer(parsed) not in layer_filter:
            continue
        matched += 1
        old_width = _num(q.atom(parsed, "width", 1))
        key = _fmt(old_width) if old_width is not None else "unknown"
        histogram[key] = histogram.get(key, 0) + 1
        if old_width is None or abs(old_width - width) <= 1e-12:
            continue
        new_node_text = _replace_width_in_segment(node_text, width)
        if new_node_text != node_text:
            edits.append((node_info.start, node_info.end, new_node_text))
            changed += 1

    result: Dict[str, Any] = {
        "success": True,
        "boardPath": str(board_path),
        "net": net,
        "netCode": code,
        "widthMm": width,
        "changed": changed,
        "segments": matched,
        "width_before_histogram": _sorted_hist(histogram),
        "layers": sorted(layer_filter) if layer_filter is not None else None,
        "dryRun": bool(dry_run),
        "written": False,
    }
    if matched == 0:
        result["note"] = f"No segments on net '{net}' matched the request; board unchanged."
        return result
    if changed == 0:
        result["note"] = (
            f"All {matched} matching segment(s) already use width {_fmt(width)} mm; "
            "board unchanged."
        )
        return result
    new_text = _splice(text, edits)
    try:
        sexpdata.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Refusing: resulting board S-expression failed to parse: {exc}")
    if dry_run:
        result["note"] = (
            f"Dry run: would resize {changed} of {matched} matching segment(s) to "
            f"{_fmt(width)} mm; no file written."
        )
        return result
    error = _write_verified(board_path, new_text)
    if error:
        return _fail(error)
    result["written"] = True
    return result


def remove_zone(
    board_path: Path,
    index: Any = None,
    net: Any = None,
    layer: Any = None,
    all: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Remove matching top-level zone nodes (requires an explicit selector)."""
    board_path = Path(board_path)
    refusal = _lock_refusal(board_path)
    if refusal:
        return refusal
    if index is None and not net and not layer and not all:
        return _fail(
            "Refusing to remove zones without a selector: provide index, net, layer, or all=true"
        )
    if index is not None:
        if (
            isinstance(index, bool)
            or not isinstance(index, (int, float))
            or not float(index).is_integer()
        ):
            return _fail("index must be a non-negative integer (0-based zone order)")
        index = int(index)
        if index < 0:
            return _fail("index must be >= 0")
    if net is not None and (not isinstance(net, str) or not net.strip()):
        return _fail("net must be a non-empty string")
    if layer is not None and (not isinstance(layer, str) or not layer.strip()):
        return _fail("layer must be a non-empty string")
    text, error = _read_board_text(board_path)
    if error or text is None:
        return _fail(error or "Board could not be read")
    try:
        board = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Board is not a valid S-expression: {exc}")
    code_to_name, _ = _net_table(board)
    try:
        nodes, _, _ = _scan_top_level(text)
    except ValueError as exc:
        return _fail(str(exc))
    zone_nodes = [node for node in nodes if node.head == "zone"]
    if index is not None and index >= len(zone_nodes):
        return _fail(
            f"Zone index {index} out of range: board has {len(zone_nodes)} zone(s)"
        )

    removed_spans: List[Tuple[int, int]] = []
    summaries: List[Dict[str, Any]] = []
    for zone_index, zone_info in enumerate(zone_nodes):
        if index is not None and zone_index != index:
            continue
        try:
            parsed = _parse_node(text[zone_info.start : zone_info.end])
        except Exception:  # noqa: BLE001
            continue
        zone_net = _zone_net_name(parsed, code_to_name)
        zone_layers = _zone_layers(parsed)
        if net is not None and zone_net != net:
            continue
        if layer is not None and layer not in zone_layers:
            continue
        bbox = _zone_bbox(parsed)
        if len(zone_layers) == 1:
            layer_value: Any = zone_layers[0]
        elif zone_layers:
            layer_value = ", ".join(zone_layers)
        else:
            layer_value = ""
        summary: Dict[str, Any] = {
            "index": zone_index,
            "net": zone_net,
            "layer": layer_value,
            "layers": zone_layers,
        }
        if bbox is not None:
            summary["bbox"] = bbox
        summaries.append(summary)
        removed_spans.append((zone_info.start, zone_info.end))

    result: Dict[str, Any] = {
        "success": True,
        "boardPath": str(board_path),
        "removed": len(summaries),
        "removed_summaries": summaries,
        "dryRun": bool(dry_run),
        "written": False,
    }
    if not removed_spans:
        result["note"] = "No zones matched the request; board unchanged."
        return result
    new_text = _splice(text, [(start, end, "") for start, end in removed_spans])
    try:
        sexpdata.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Refusing: resulting board S-expression failed to parse: {exc}")
    if dry_run:
        result["note"] = f"Dry run: would remove {len(summaries)} zone(s); no file written."
        return result
    error = _write_verified(board_path, new_text)
    if error:
        return _fail(error)
    result["written"] = True
    return result


def _normalize_points(points: Any) -> Tuple[Optional[List[Tuple[float, float]]], Optional[str]]:
    if not isinstance(points, (list, tuple)) or len(points) < 2:
        return None, "points must be an array of at least 2 {x, y} or [x, y] points"
    normalized: List[Tuple[float, float]] = []
    for i, point in enumerate(points):
        if isinstance(point, dict):
            if "x" not in point or "y" not in point:
                return None, f"points[{i}] must have x and y"
            x, y = point.get("x"), point.get("y")
        elif isinstance(point, (list, tuple)) and len(point) == 2:
            x, y = point[0], point[1]
        else:
            return None, f"points[{i}] must be {{x, y}} or [x, y]"
        if isinstance(x, bool) or isinstance(y, bool):
            return None, f"points[{i}] x and y must be finite numbers"
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return None, f"points[{i}] x and y must be finite numbers"
        xf, yf = float(x), float(y)
        if not math.isfinite(xf) or not math.isfinite(yf):
            return None, f"points[{i}] x and y must be finite numbers"
        normalized.append((xf, yf))
    for i in range(len(normalized) - 1):
        x1, y1 = normalized[i]
        x2, y2 = normalized[i + 1]
        if math.hypot(x2 - x1, y2 - y1) <= 1e-9:
            return (
                None,
                f"points[{i}] and points[{i + 1}] are identical or too close "
                "(zero-length segment)",
            )
    return normalized, None


def _line_indent_at(text: str, pos: int) -> str:
    line_start = text.rfind("\n", 0, pos) + 1
    index = line_start
    while index < len(text) and text[index] in " \t":
        index += 1
    return text[line_start:index]


def _insert_top_level(text: str, node_texts: List[str]) -> str:
    nodes, root_start, root_end = _scan_top_level(text)
    last_nl = text.rfind("\n", 0, root_end)
    if last_nl != -1 and text[last_nl + 1 : root_end].strip() == "":
        insert_at = last_nl + 1
        indent = _line_indent_at(text, nodes[-1].start) if nodes else ""
        if not indent:
            indent = "\t" if "\t" in text else "  "
        block = "".join(f"{indent}{node}\n" for node in node_texts)
        return text[:insert_at] + block + text[insert_at:]
    return text[:root_end] + "".join(node_texts) + text[root_end:]


def route_polyline(
    board_path: Path,
    net: Any,
    layer: Any,
    width_mm: Any,
    points: Any,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Insert straight top-level segment nodes between consecutive points."""
    board_path = Path(board_path)
    refusal = _lock_refusal(board_path)
    if refusal:
        return refusal
    if not isinstance(net, str) or not net.strip():
        return _fail("net must be a non-empty net name")
    if not isinstance(layer, str) or not layer.strip():
        return _fail("layer must be a non-empty layer name")
    width, error = _validate_width(width_mm, "widthMm")
    if error or width is None:
        return _fail(error or "Invalid widthMm")
    normalized, error = _normalize_points(points)
    if error or normalized is None:
        return _fail(error or "Invalid points")
    text, error = _read_board_text(board_path)
    if error or text is None:
        return _fail(error or "Board could not be read")
    try:
        board = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Board is not a valid S-expression: {exc}")
    _, name_to_code = _net_table(board)
    code, error = _resolve_net(net, name_to_code)
    if error:
        return _fail(error)
    try:
        _scan_top_level(text)
    except ValueError as exc:
        return _fail(str(exc))

    new_nodes: List[str] = []
    uuids: List[str] = []
    total_length = 0.0
    escaped_layer = _escape_sexp_string(layer)
    net_ref = str(code) if code is not None else f'"{_escape_sexp_string(net)}"'
    for i in range(len(normalized) - 1):
        x1, y1 = normalized[i]
        x2, y2 = normalized[i + 1]
        total_length += math.hypot(x2 - x1, y2 - y1)
        segment_uuid = str(uuid.uuid4())
        uuids.append(segment_uuid)
        new_nodes.append(
            f"(segment (start {_fmt(x1)} {_fmt(y1)}) (end {_fmt(x2)} {_fmt(y2)}) "
            f'(width {_fmt(width)}) (layer "{escaped_layer}") (net {net_ref}) '
            f'(uuid "{segment_uuid}"))'
        )
    try:
        new_text = _insert_top_level(text, new_nodes)
        sexpdata.loads(new_text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Refusing: resulting board S-expression failed to parse: {exc}")

    result: Dict[str, Any] = {
        "success": True,
        "boardPath": str(board_path),
        "net": net,
        "netCode": code,
        "layer": layer,
        "widthMm": width,
        "segments": len(new_nodes),
        "lengthMm": round(total_length, 6),
        "uuids": uuids,
        "dryRun": bool(dry_run),
        "written": False,
        "note": "Only straight track segments on the requested layer were added; "
        "no vias, layer changes or net-table edits were made. Run DRC/refill as needed.",
    }
    if dry_run:
        result["note"] = (
            f"Dry run: would add {len(new_nodes)} segment(s) on {layer} for net "
            f"'{net}'; no file written."
        )
        return result
    error = _write_verified(board_path, new_text)
    if error:
        return _fail(error)
    result["written"] = True
    return result


# ---------------------------------------------------------------------------
# Read-only inventory
# ---------------------------------------------------------------------------


def board_inventory(board_path: Path) -> Dict[str, Any]:
    """Compact read-only inventory of a saved board file."""
    board_path = Path(board_path)
    text, error = _read_board_text(board_path)
    if error or text is None:
        return _fail(error or "Board could not be read")
    try:
        board = sexpdata.loads(text)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Board is not a valid S-expression: {exc}")
    code_to_name, name_to_code = _net_table(board)

    outline = q.board_outline(board)
    outline_info: Dict[str, Any]
    if outline.get("found"):
        bbox = outline.get("bbox")
        points = outline.get("points") or []
        closed = bool(outline.get("closed", False))
        area_mm2: Optional[float] = None
        if outline.get("kind") == "gr_rect" and bbox:
            area_mm2 = round((bbox[2] - bbox[0]) * (bbox[3] - bbox[1]), 4)
        elif closed and len(points) >= 4:
            area_mm2 = round(abs(_polygon_area(points)), 4)
        outline_info = {
            "found": True,
            "kind": outline.get("kind"),
            "closed": closed,
            "bbox": bbox,
            "area_mm2": area_mm2,
        }
    else:
        outline_info = {
            "found": False,
            "kind": None,
            "closed": False,
            "bbox": None,
            "area_mm2": None,
        }

    footprints = q.board_footprints(board)
    fp_by_layer: Dict[str, int] = {}
    for footprint in footprints:
        layer = footprint.get("layer") or "unknown"
        fp_by_layer[layer] = fp_by_layer.get(layer, 0) + 1

    tracks = q.board_tracks(board)
    length_by_layer: Dict[str, float] = {}
    width_histogram: Dict[str, int] = {}
    total_length = 0.0
    for track in tracks:
        length = math.hypot(
            track["end"][0] - track["start"][0], track["end"][1] - track["start"][1]
        )
        total_length += length
        layer = track["layer"] or "unknown"
        length_by_layer[layer] = length_by_layer.get(layer, 0.0) + length
        width_key = _fmt(track["width"])
        width_histogram[width_key] = width_histogram.get(width_key, 0) + 1

    drill_histogram: Dict[str, int] = {}
    size_histogram: Dict[str, int] = {}
    via_nodes = q.top_level(board, "via")
    for via in via_nodes:
        drill = _num(q.atom(via, "drill", 1))
        size = _num(q.atom(via, "size", 1))
        drill_key = _fmt(drill) if drill is not None else "unknown"
        size_key = _fmt(size) if size is not None else "unknown"
        drill_histogram[drill_key] = drill_histogram.get(drill_key, 0) + 1
        size_histogram[size_key] = size_histogram.get(size_key, 0) + 1

    zones = q.top_level(board, "zone")
    zone_by_layer: Dict[str, int] = {}
    zone_by_net: Dict[str, int] = {}
    for zone in zones:
        zone_net = _zone_net_name(zone, code_to_name) or "(unnamed)"
        zone_by_net[zone_net] = zone_by_net.get(zone_net, 0) + 1
        zone_layers = _zone_layers(zone) or ["(unknown)"]
        for layer in zone_layers:
            zone_by_layer[layer] = zone_by_layer.get(layer, 0) + 1

    pad_counts: Dict[str, int] = {}
    for footprint in q.top_level(board, "footprint"):
        for pad in q.children(footprint, "pad"):
            code, name = _net_ref(pad)
            resolved = name or (code_to_name.get(code, "") if code is not None else "")
            if not resolved:
                continue
            pad_counts[resolved] = pad_counts.get(resolved, 0) + 1
    nets_with_pads = [
        {"net": name, "pad_count": count}
        for name, count in pad_counts.items()
        if count >= 2
    ]
    nets_with_pads.sort(key=lambda item: (-item["pad_count"], item["net"]))
    total_nets = len(nets_with_pads)

    return {
        "success": True,
        "boardPath": str(board_path),
        "netTableCount": len(q.top_level(board, "net")) or len(name_to_code),
        "outline": outline_info,
        "footprints": {
            "count": len(footprints),
            "by_layer": dict(sorted(fp_by_layer.items())),
        },
        "segments": {
            "count": len(tracks),
            "total_length_mm": round(total_length, 4),
            "length_mm_by_layer": {
                layer: round(length, 4) for layer, length in sorted(length_by_layer.items())
            },
            "width_histogram": _sorted_hist(width_histogram),
        },
        "vias": {
            "count": len(via_nodes),
            "drill_mm_histogram": _sorted_hist(drill_histogram),
            "size_mm_histogram": _sorted_hist(size_histogram),
        },
        "zones": {
            "count": len(zones),
            "by_layer": dict(sorted(zone_by_layer.items())),
            "by_net": dict(sorted(zone_by_net.items())),
        },
        "nets": {
            "with_pads_ge_2": nets_with_pads[:NET_LIST_CAP],
            "total_with_pads_ge_2": total_nets,
            "truncated": total_nets > NET_LIST_CAP,
        },
        "coverage": {
            "source": "saved board file (.kicad_pcb S-expression parse)",
            "drc": "not run",
            "note": "File-based inventory from the saved .kicad_pcb only (no DRC, no "
            "connectivity check): pads/tracks/vias/zones as stored in the file; zones "
            "are counted, not refilled. Net list capped at "
            f"{NET_LIST_CAP}. Board area is reported only for a closed rectangle/polygon outline.",
        },
    }
