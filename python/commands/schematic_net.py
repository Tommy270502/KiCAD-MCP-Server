"""Schematic bus / junction / net-label authoring helpers.

All mutations are raw-text edits validated by a string-aware balanced-paren
scan: existing nodes are preserved byte-for-byte, new top-level nodes are
inserted before the root closing paren, and a removed node is sliced out with
its line.  Writes are atomic (temp file in the same directory + ``os.replace``)
and the result is re-parsed to prove the schematic is still well-formed.

Scope / limits:

* KiCad stores wires and buses as separate two-point nodes, so a bus polyline
  is written as one ``(bus ...)`` node per consecutive point pair.
* ``rename_schematic_net`` only rewrites the name token of top-level ``label``,
  ``global_label`` and ``hierarchical_label`` nodes.  Pin names, sheet pins,
  symbol properties, netclass assignments and bus aliases are not renamed.
* File-level parsing only: connectivity and ERC are not verified.
"""

from __future__ import annotations

import math
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import sexpdata

from commands.quality import child, children, coords, head, parse_sexp, top_level
from utils.file_io import read_text_preserve_newline
from utils.sexpr_format import escape_sexpr_string

LABEL_TYPES = ("label", "global_label", "hierarchical_label")
DEFAULT_GRID_MM = 1.27
DEFAULT_BUS_ENTRY_SIZE_MM = 2.54
DEFAULT_DELETE_TOLERANCE_MM = 0.5
JUNCTION_DUPLICATE_TOLERANCE_MM = 0.01

_EDIT_COVERAGE_NOTE = "File-level edit only; connectivity/ERC not verified."


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


# ---------------------------------------------------------------------------
# Value / path helpers
# ---------------------------------------------------------------------------


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(value: float) -> str:
    """Compact decimal formatting for KiCad coordinates (mm)."""
    if abs(value) < 1e-12:
        value = 0.0
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text not in ("", "-0") else "0"


def _snap_to_grid(value: float, grid_mm: float) -> float:
    return round(round(value / grid_mm) * grid_mm, 6)


def _require_schematic(schematic_path: Any) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    if not schematic_path:
        return None, _fail("schematicPath is required")
    path = Path(str(schematic_path))
    if not path.is_file():
        return None, _fail(f"Schematic not found: {path}")
    return path, None


def _parse_root(path: Path) -> Tuple[Optional[Any], Optional[Dict[str, Any]]]:
    try:
        root = parse_sexp(path)
    except Exception as exc:  # noqa: BLE001 - report parse failure, never crash
        return None, _fail(f"Could not parse schematic as S-expression: {exc}")
    if head(root) != "kicad_sch":
        return None, _fail("File is not a kicad_sch schematic")
    return root, None


def _validate_grid(grid_mm: Any) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
    grid = _finite_number(grid_mm)
    if grid is None or grid <= 0:
        return None, _fail("gridMm must be a finite number greater than 0")
    return grid, None


def _parse_point(point: Any, index: int) -> Tuple[Optional[Tuple[float, float]], Optional[str]]:
    if isinstance(point, dict):
        if "x" not in point or "y" not in point:
            return None, f"points[{index}] must be {{x, y}} or [x, y]"
        raw_x, raw_y = point["x"], point["y"]
    elif isinstance(point, (list, tuple)):
        if len(point) != 2:
            return None, f"points[{index}] must be {{x, y}} or [x, y]"
        raw_x, raw_y = point
    else:
        return None, f"points[{index}] must be {{x, y}} or [x, y]"
    x, y = _finite_number(raw_x), _finite_number(raw_y)
    if x is None or y is None:
        return None, f"points[{index}] coordinates must be finite numbers"
    return (x, y), None


def _parse_xy(value: Any, label: str) -> Tuple[Optional[Tuple[float, float]], Optional[Dict[str, Any]]]:
    if isinstance(value, dict):
        raw_x, raw_y = value.get("x"), value.get("y")
    elif isinstance(value, (list, tuple)) and len(value) == 2:
        raw_x, raw_y = value
    else:
        return None, _fail(f"{label} must be {{x, y}}")
    x, y = _finite_number(raw_x), _finite_number(raw_y)
    if x is None or y is None:
        return None, _fail(f"{label} coordinates must be finite numbers")
    return (x, y), None


# ---------------------------------------------------------------------------
# Raw-text structure scanning / editing
# ---------------------------------------------------------------------------


def _scan_root(text: str) -> Tuple[int, int, List[Tuple[int, int]]]:
    """Return (root_open, root_close, child_spans) for the single root list.

    Parentheses inside quoted tokens are ignored, matching KiCad's lexer.
    """
    spans: List[Tuple[int, int]] = []
    depth = 0
    in_string = False
    root_open = -1
    root_close = -1
    child_start = -1
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
        elif ch == "(":
            if depth == 0:
                if root_open != -1:
                    raise ValueError("multiple top-level S-expressions")
                root_open = i
            depth += 1
            if depth == 2:
                child_start = i
        elif ch == ")":
            if depth == 0:
                raise ValueError("unbalanced closing parenthesis")
            depth -= 1
            if depth == 1 and child_start != -1:
                spans.append((child_start, i + 1))
                child_start = -1
            elif depth == 0:
                root_close = i
        i += 1
    if root_open == -1 or root_close == -1 or depth != 0:
        raise ValueError("could not find a single balanced top-level S-expression")
    if text[root_close + 1 :].strip():
        raise ValueError("unexpected text after the top-level S-expression")
    return root_open, root_close, spans


def _scan_or_fail(
    text: str,
) -> Tuple[Optional[Tuple[int, int, List[Tuple[int, int]]]], Optional[Dict[str, Any]]]:
    try:
        return _scan_root(text), None
    except ValueError as exc:
        return None, _fail(f"Could not scan schematic structure: {exc}")


def _insert_nodes(
    text: str,
    spans: List[Tuple[int, int]],
    root_close: int,
    node_texts: List[str],
) -> str:
    """Insert top-level node strings before the root closing paren."""
    indent = "  "
    for start, _end in spans:
        line_start = text.rfind("\n", 0, start) + 1
        prefix = text[line_start:start]
        if prefix and not prefix.strip():
            indent = prefix
            break

    block = "\n".join(indent + node for node in node_texts)
    close_line_start = text.rfind("\n", 0, root_close) + 1
    closing_prefix = text[close_line_start:root_close]
    if close_line_start > 0 and not closing_prefix.strip():
        # Root closing paren is on its own line (the usual KiCad layout).
        return text[:close_line_start] + block + "\n" + text[close_line_start:]
    if text[:root_close].endswith("\n"):
        return text[:root_close] + block + "\n" + text[root_close:]
    return text[:root_close] + "\n" + block + "\n" + text[root_close:]


def _line_span_for_node(text: str, start: int, end: int) -> Tuple[int, int]:
    """Expand a node span to its whole line when the node stands alone."""
    line_start = start
    prev_nl = text.rfind("\n", 0, start)
    if prev_nl != -1 and not text[prev_nl + 1 : start].strip():
        line_start = prev_nl + 1

    line_end = end
    next_nl = text.find("\n", end)
    if next_nl != -1 and not text[end:next_nl].strip():
        line_end = next_nl + 1
    elif next_nl == -1 and not text[end:].strip():
        line_end = len(text)
    return line_start, line_end


def _write_atomic_verified(path: Path, new_text: str, newline: str) -> None:
    """Validate, atomically replace *path*, then re-parse the written file."""
    sexpdata.loads(new_text)
    directory = str(path.parent) or "."
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            handle.write(new_text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise
    parse_sexp(path)


# ---------------------------------------------------------------------------
# Node text builders / parsers
# ---------------------------------------------------------------------------


def _bus_node_text(x1: float, y1: float, x2: float, y2: float, node_uuid: str) -> str:
    return (
        f'(bus (pts (xy {_fmt(x1)} {_fmt(y1)}) (xy {_fmt(x2)} {_fmt(y2)})) '
        f'(stroke (width 0) (type default)) (uuid "{node_uuid}"))'
    )


def _bus_entry_node_text(
    x: float, y: float, size_x: float, size_y: float, node_uuid: str
) -> str:
    return (
        f'(bus_entry (at {_fmt(x)} {_fmt(y)}) (size {_fmt(size_x)} {_fmt(size_y)}) '
        f'(stroke (width 0) (type default)) (uuid "{node_uuid}"))'
    )


def _junction_node_text(x: float, y: float, node_uuid: str) -> str:
    return (
        f'(junction (at {_fmt(x)} {_fmt(y)}) (diameter 0) (color 0 0 0 0) '
        f'(uuid "{node_uuid}"))'
    )


def _xy_points(node: Any) -> Optional[List[Tuple[float, float]]]:
    pts = child(node, "pts")
    if not isinstance(pts, list):
        return None
    points: List[Tuple[float, float]] = []
    for xy in children(pts, "xy"):
        if len(xy) >= 3:
            x, y = _finite_number(xy[1]), _finite_number(xy[2])
            if x is not None and y is not None:
                points.append((x, y))
    return points if len(points) >= 2 else None


def _distance_to_segment(
    point: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float]
) -> float:
    px, py = point
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    length_sq = dx * dx + dy * dy
    if length_sq == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _buses_touching(
    root: Any, point: Tuple[float, float], tolerance: float
) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for bus in top_level(root, "bus"):
        points = _xy_points(bus)
        if not points:
            continue
        start, end = points[0], points[-1]
        if max(abs(start[0] - point[0]), abs(start[1] - point[1])) < tolerance:
            at = "start"
        elif max(abs(end[0] - point[0]), abs(end[1] - point[1])) < tolerance:
            at = "end"
        elif any(
            _distance_to_segment(point, a, b) < tolerance
            for a, b in zip(points, points[1:])
        ):
            at = "middle"
        else:
            continue
        found.append(
            {
                "start": {"x": start[0], "y": start[1]},
                "end": {"x": end[0], "y": end[1]},
                "at": at,
            }
        )
    return found


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def add_bus(
    schematic_path: Any,
    points: Any,
    grid_mm: Any = DEFAULT_GRID_MM,
    snap: bool = True,
) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    grid, error = _validate_grid(grid_mm)
    if error:
        return error

    if not isinstance(points, (list, tuple)) or len(points) < 2:
        return _fail("points must be an array of at least 2 points")
    parsed: List[Tuple[float, float]] = []
    for index, raw_point in enumerate(points):
        point, message = _parse_point(raw_point, index)
        if message:
            return _fail(message)
        assert point is not None
        parsed.append(point)

    if snap:
        parsed = [(_snap_to_grid(x, grid), _snap_to_grid(y, grid)) for x, y in parsed]
    for index in range(len(parsed) - 1):
        a, b = parsed[index], parsed[index + 1]
        if abs(a[0] - b[0]) < 1e-9 and abs(a[1] - b[1]) < 1e-9:
            return _fail(
                f"Consecutive points {index} and {index + 1} are identical"
                + (f" after snapping to grid {_fmt(grid)} mm" if snap else "")
                + "; each bus segment needs distinct endpoints"
            )

    _root, error = _parse_root(path)
    if error:
        return error
    text, newline = read_text_preserve_newline(path)
    scan, error = _scan_or_fail(text)
    if error:
        return error
    assert scan is not None
    _root_open, root_close, spans = scan

    segments: List[Dict[str, Any]] = []
    node_texts: List[str] = []
    for index in range(len(parsed) - 1):
        x1, y1 = parsed[index]
        x2, y2 = parsed[index + 1]
        node_uuid = str(uuid.uuid4())
        segments.append(
            {
                "start": {"x": x1, "y": y1},
                "end": {"x": x2, "y": y2},
                "uuid": node_uuid,
            }
        )
        node_texts.append(_bus_node_text(x1, y1, x2, y2, node_uuid))

    new_text = _insert_nodes(text, spans, root_close, node_texts)
    try:
        _write_atomic_verified(path, new_text, newline)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Failed to write schematic: {exc}")

    return {
        "success": True,
        "segments": segments,
        "count": len(segments),
        "points": [{"x": x, "y": y} for x, y in parsed],
        "gridMm": grid,
        "snap": bool(snap),
        "file": str(path),
        "coverage": {"note": _EDIT_COVERAGE_NOTE},
    }


def add_bus_entry(
    schematic_path: Any,
    x: Any,
    y: Any,
    size_x: Any = DEFAULT_BUS_ENTRY_SIZE_MM,
    size_y: Any = DEFAULT_BUS_ENTRY_SIZE_MM,
    snap: bool = True,
    grid_mm: Any = DEFAULT_GRID_MM,
) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    grid, error = _validate_grid(grid_mm)
    if error:
        return error
    fx, fy = _finite_number(x), _finite_number(y)
    if fx is None or fy is None:
        return _fail("x and y must be finite numbers")
    sx, sy = _finite_number(size_x), _finite_number(size_y)
    if sx is None or sy is None:
        return _fail("sizeX and sizeY must be finite numbers")
    if sx == 0 or sy == 0:
        return _fail("sizeX and sizeY must be non-zero")
    if snap:
        fx = _snap_to_grid(fx, grid)
        fy = _snap_to_grid(fy, grid)

    _root, error = _parse_root(path)
    if error:
        return error
    text, newline = read_text_preserve_newline(path)
    scan, error = _scan_or_fail(text)
    if error:
        return error
    assert scan is not None
    _root_open, root_close, spans = scan

    node_uuid = str(uuid.uuid4())
    node_text = _bus_entry_node_text(fx, fy, sx, sy, node_uuid)
    new_text = _insert_nodes(text, spans, root_close, [node_text])
    try:
        _write_atomic_verified(path, new_text, newline)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Failed to write schematic: {exc}")

    return {
        "success": True,
        "placement": {
            "at": {"x": fx, "y": fy},
            "size": {"x": sx, "y": sy},
            "uuid": node_uuid,
        },
        "gridMm": grid,
        "snap": bool(snap),
        "file": str(path),
        "coverage": {"note": _EDIT_COVERAGE_NOTE},
    }


def delete_bus(
    schematic_path: Any,
    start: Any,
    end: Any,
    tolerance_mm: Any = DEFAULT_DELETE_TOLERANCE_MM,
) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    tolerance = _finite_number(tolerance_mm)
    if tolerance is None or tolerance <= 0:
        return _fail("toleranceMm must be a finite number greater than 0")
    start_point, error = _parse_xy(start, "start")
    if error:
        return error
    end_point, error = _parse_xy(end, "end")
    if error:
        return error
    assert start_point is not None and end_point is not None
    sx, sy = start_point
    ex, ey = end_point

    root, error = _parse_root(path)
    if error:
        return error
    text, newline = read_text_preserve_newline(path)
    scan, error = _scan_or_fail(text)
    if error:
        return error
    assert scan is not None
    _root_open, _root_close, spans = scan

    for node_start, node_end in spans:
        try:
            node = sexpdata.loads(text[node_start:node_end])
        except Exception:  # noqa: BLE001 - skip malformed child spans
            continue
        if head(node) != "bus":
            continue
        points = _xy_points(node)
        if not points:
            continue
        x1, y1 = points[0]
        x2, y2 = points[-1]
        match_fwd = (
            abs(x1 - sx) < tolerance
            and abs(y1 - sy) < tolerance
            and abs(x2 - ex) < tolerance
            and abs(y2 - ey) < tolerance
        )
        match_rev = (
            abs(x1 - ex) < tolerance
            and abs(y1 - ey) < tolerance
            and abs(x2 - sx) < tolerance
            and abs(y2 - sy) < tolerance
        )
        if not (match_fwd or match_rev):
            continue
        del_start, del_end = _line_span_for_node(text, node_start, node_end)
        new_text = text[:del_start] + text[del_end:]
        try:
            _write_atomic_verified(path, new_text, newline)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"Failed to write schematic: {exc}")
        remaining = 0
        try:
            reparsed = parse_sexp(path)
            remaining = len(top_level(reparsed, "bus"))
        except Exception:  # noqa: BLE001 - the write already re-parsed successfully
            remaining = -1
        return {
            "success": True,
            "deleted": {
                "start": {"x": x1, "y": y1},
                "end": {"x": x2, "y": y2},
            },
            "count": remaining,
            "file": str(path),
            "coverage": {"note": _EDIT_COVERAGE_NOTE},
        }

    buses_at_start = _buses_touching(root, (sx, sy), tolerance)
    buses_at_end = _buses_touching(root, (ex, ey), tolerance)

    def fmt(point: Dict[str, Any]) -> str:
        return f"({point['x']:g}, {point['y']:g})"

    def describe(
        label: str, point: Tuple[float, float], buses: List[Dict[str, Any]]
    ) -> str:
        where = f"({float(point[0]):g}, {float(point[1]):g})"
        if not buses:
            return f"No bus touches {label} {where}."
        parts = [
            f"{fmt(bus['start'])} -> {fmt(bus['end'])}"
            + (" (passes through)" if bus["at"] == "middle" else "")
            for bus in buses
        ]
        return f"Buses at {label} {where}: " + "; ".join(parts) + "."

    message = (
        "No matching bus found. A delete removes one bus segment whose two stored end "
        f"points are both within {tolerance:g} mm of start and end (in either order); "
        "a run split into several segments at a junction or a T has to be deleted one "
        "segment at a time. "
        + describe("start", (sx, sy), buses_at_start)
        + " "
        + describe("end", (ex, ey), buses_at_end)
    )
    return {
        "success": False,
        "message": message,
        "busesAtStart": buses_at_start,
        "busesAtEnd": buses_at_end,
    }


def list_buses(schematic_path: Any) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    root, error = _parse_root(path)
    if error:
        return error

    buses: List[Dict[str, Any]] = []
    for bus in top_level(root, "bus"):
        points = _xy_points(bus)
        if not points:
            continue
        start, end = points[0], points[-1]
        length = sum(
            math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:])
        )
        buses.append(
            {
                "start": {"x": start[0], "y": start[1]},
                "end": {"x": end[0], "y": end[1]},
                "lengthMm": round(length, 4),
            }
        )

    bus_entries: List[Dict[str, Any]] = []
    for entry in top_level(root, "bus_entry"):
        at = coords(entry, "at")
        size = coords(entry, "size")
        if at and len(at) >= 2 and size and len(size) >= 2:
            bus_entries.append(
                {
                    "at": {"x": at[0], "y": at[1]},
                    "size": {"x": size[0], "y": size[1]},
                }
            )

    bus_aliases: List[Dict[str, Any]] = []
    for alias_node in top_level(root, "bus_alias"):
        if not isinstance(alias_node, list) or len(alias_node) < 2:
            continue
        name = str(alias_node[1])
        members_node = child(alias_node, "members")
        if isinstance(members_node, list):
            member_atoms = members_node[1:]
        else:
            member_atoms = alias_node[2:]
        members = [
            str(member)
            for member in member_atoms
            if isinstance(member, (str, sexpdata.Symbol))
        ]
        bus_aliases.append({"name": name, "members": members})

    candidate_bus_labels: List[Dict[str, Any]] = []
    for kind in LABEL_TYPES:
        for label_node in top_level(root, kind):
            if not isinstance(label_node, list) or len(label_node) < 2:
                continue
            name = str(label_node[1])
            if "[" in name and "]" in name:
                item: Dict[str, Any] = {"kind": kind, "name": name}
                at = coords(label_node, "at")
                if at and len(at) >= 2:
                    item["at"] = {"x": at[0], "y": at[1]}
                candidate_bus_labels.append(item)

    return {
        "success": True,
        "buses": buses,
        "bus_entries": bus_entries,
        "bus_aliases": bus_aliases,
        "candidate_bus_labels": candidate_bus_labels,
        "file": str(path),
        "coverage": {
            "note": "File-level parse only; connectivity/ERC not verified.",
            "scope": "Top-level nodes of this .kicad_sch only; sub-sheets are not traversed.",
            "bus_segments": len(buses),
            "bus_entries": len(bus_entries),
            "bus_aliases": len(bus_aliases),
        },
    }


def add_junction(schematic_path: Any, x: Any, y: Any) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    fx, fy = _finite_number(x), _finite_number(y)
    if fx is None or fy is None:
        return _fail("x and y must be finite numbers")

    root, error = _parse_root(path)
    if error:
        return error
    existing = top_level(root, "junction")
    for junction in existing:
        at = coords(junction, "at")
        if (
            at
            and len(at) >= 2
            and math.hypot(fx - at[0], fy - at[1]) <= JUNCTION_DUPLICATE_TOLERANCE_MM
        ):
            return _fail(
                f"A junction already exists at ({_fmt(at[0])}, {_fmt(at[1])}), "
                f"within {JUNCTION_DUPLICATE_TOLERANCE_MM:g} mm of "
                f"({_fmt(fx)}, {_fmt(fy)})",
                existingJunction={"x": at[0], "y": at[1]},
            )

    text, newline = read_text_preserve_newline(path)
    scan, error = _scan_or_fail(text)
    if error:
        return error
    assert scan is not None
    _root_open, root_close, spans = scan

    node_uuid = str(uuid.uuid4())
    node_text = _junction_node_text(fx, fy, node_uuid)
    new_text = _insert_nodes(text, spans, root_close, [node_text])
    try:
        _write_atomic_verified(path, new_text, newline)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Failed to write schematic: {exc}")

    return {
        "success": True,
        "junction": {"x": fx, "y": fy, "uuid": node_uuid},
        "count": len(existing) + 1,
        "file": str(path),
        "coverage": {"note": _EDIT_COVERAGE_NOTE},
    }


def _validate_net_name(name: Any, label: str) -> Optional[Dict[str, Any]]:
    if not isinstance(name, str) or name == "":
        return _fail(f"{label} must be a non-empty string")
    if not name.strip():
        return _fail(f"{label} must not be blank")
    if any(ch in name for ch in ('"', "'", "\n", "\r")):
        return _fail(f"{label} must not contain quotes or newlines")
    return None


def _normalize_label_types(
    label_types: Any,
) -> Tuple[Optional[List[str]], Optional[Dict[str, Any]]]:
    if label_types is None:
        return list(LABEL_TYPES), None
    if isinstance(label_types, str) or not isinstance(label_types, (list, tuple)):
        return None, _fail(
            "labelTypes must be an array of label/global_label/hierarchical_label"
        )
    if not label_types:
        return None, _fail("labelTypes must contain at least one label type")
    normalized: List[str] = []
    for raw in label_types:
        kind = str(raw)
        if kind not in LABEL_TYPES:
            return None, _fail(
                f"Invalid label type {raw!r}; expected one of {', '.join(LABEL_TYPES)}"
            )
        if kind not in normalized:
            normalized.append(kind)
    return normalized, None


def _label_name_token_span(
    text: str, node_start: int, node_end: int, expected_head: str
) -> Optional[Tuple[int, int]]:
    """Span of the quoted name token that immediately follows a label head."""
    i = node_start
    if i >= node_end or text[i] != "(":
        return None
    i += 1
    while i < node_end and text[i].isspace():
        i += 1
    head_start = i
    while i < node_end and not text[i].isspace() and text[i] not in "()":
        i += 1
    if text[head_start:i] != expected_head:
        return None
    while i < node_end and text[i].isspace():
        i += 1
    if i >= node_end or text[i] != '"':
        return None
    quote_start = i
    i += 1
    while i < node_end:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            return quote_start, i + 1
        i += 1
    return None


def rename_schematic_net(
    schematic_path: Any,
    old_name: Any,
    new_name: Any,
    label_types: Any = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    path, error = _require_schematic(schematic_path)
    if error:
        return error
    error = _validate_net_name(old_name, "oldName")
    if error:
        return error
    error = _validate_net_name(new_name, "newName")
    if error:
        return error
    if old_name == new_name:
        return _fail("oldName and newName are identical; nothing to rename")
    selected_types, error = _normalize_label_types(label_types)
    if error:
        return error
    assert selected_types is not None

    _root, error = _parse_root(path)
    if error:
        return error
    text, newline = read_text_preserve_newline(path)
    scan, error = _scan_or_fail(text)
    if error:
        return error
    assert scan is not None
    _root_open, _root_close, spans = scan

    counts = {kind: 0 for kind in LABEL_TYPES}
    changed_positions: List[Dict[str, Any]] = []
    replacements: List[Tuple[int, int]] = []

    for node_start, node_end in spans:
        try:
            node = sexpdata.loads(text[node_start:node_end])
        except Exception:  # noqa: BLE001 - skip malformed child spans
            continue
        kind = head(node)
        if kind not in selected_types:
            continue
        if not isinstance(node, list) or len(node) < 2 or not isinstance(node[1], str):
            continue
        if node[1] != old_name:
            continue
        token_span = _label_name_token_span(text, node_start, node_end, kind)
        if token_span is None:
            continue
        counts[kind] += 1
        replacements.append(token_span)
        position: Dict[str, Any] = {"type": kind}
        at = coords(node, "at")
        if at and len(at) >= 2:
            position["at"] = {"x": at[0], "y": at[1]}
        changed_positions.append(position)

    total = len(replacements)
    new_token = '"' + escape_sexpr_string(new_name) + '"'
    new_text = text
    for token_start, token_end in sorted(replacements, key=lambda span: span[0], reverse=True):
        new_text = new_text[:token_start] + new_token + new_text[token_end:]

    written = False
    if total and not dry_run:
        try:
            _write_atomic_verified(path, new_text, newline)
        except Exception as exc:  # noqa: BLE001
            return _fail(f"Failed to write schematic: {exc}")
        written = True

    result: Dict[str, Any] = {
        "success": True,
        "oldName": old_name,
        "newName": new_name,
        "labelTypes": selected_types,
        "dryRun": bool(dry_run),
        "counts": counts,
        "total": total,
        "changedPositions": changed_positions,
        "written": written,
        "file": str(path),
        "coverage": {
            "note": "Only top-level label, global_label and hierarchical_label nodes are "
            "renamed; pin names, sheet pins, symbol properties, netclass assignments and "
            "bus aliases are not renamed. File-level edit only; connectivity/ERC not verified.",
            "renamedOnly": selected_types,
        },
    }
    if total == 0:
        result["message"] = "No matching labels found; no change made."
    elif dry_run:
        result["message"] = f"Dry run: would rename {total} label(s) from {old_name!r} to {new_name!r}."
    return result
