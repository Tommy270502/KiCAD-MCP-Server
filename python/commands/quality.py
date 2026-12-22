"""Quality / manufacturing-safety helpers for the kicad-mcp server.

Pure, file-based analysis of ``.kicad_pcb`` / ``.kicad_sch`` S-expressions
(no ``pcbnew`` import), plus the pure calculators (IPC-2152-adjacent trace
sizing, Wheeler microstrip/stripline impedance), BOM auditing, pattern
definitions and the LTspice ``.raw`` parser.  The MCP handlers that call
these live in :mod:`commands.quality_handlers`.

Design rules followed here:

* A result is evidence, not a claim.  Every function returns a ``coverage``
  dict naming what could and could not be established, and ``success`` is
  only True when the requested analysis actually ran.
* Heuristics are labelled as such (fiducial detection, decoupling
  proximity).  A heuristic never overrides a direct check.
* Nothing here writes to a project file except ``generate_panel_pcb``
  (writes a *new* file) and ``restore_snapshot`` (in the handlers, which
  snapshots first).  Analysis is read-only.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import re
import struct
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import sexpdata
from utils.sheet_tree import sheet_chains, sheet_tree

POWER_NET_RE = re.compile(
    r"^(\+?\d+V\d*|VCC|VDD|VBAT|VIN|VOUT|\+3V3|\+5V|\+12V|3V3|5V|12V|GND|DGND|AGND)$", re.IGNORECASE
)
CAP_VALUE_RE = re.compile(r"^\d+(\.\d+)?\s*(pF|nF|uF|µF|μF|F|p|n|u|µ|μ)$", re.IGNORECASE)


# ---------------------------------------------------------------------------
# S-expression helpers
# ---------------------------------------------------------------------------


def parse_sexp(path: Path) -> Any:
    return sexpdata.loads(Path(path).read_text(encoding="utf-8", errors="replace"))


def head(node: Any) -> Optional[str]:
    if isinstance(node, list) and node and isinstance(node[0], (str, sexpdata.Symbol)):
        return str(node[0])
    return None


def children(node: Any, name: str) -> List[Any]:
    if not isinstance(node, list):
        return []
    return [c for c in node if isinstance(c, list) and head(c) == name]


def child(node: Any, name: str) -> Optional[Any]:
    found = children(node, name)
    return found[0] if found else None


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def atom(node: Any, name: str, index: int = 1) -> Any:
    """First scalar after the head of the first ``(name ...)`` child."""
    found = child(node, name)
    if isinstance(found, list) and len(found) > index:
        return found[index]
    return None


def net_name(node: Any) -> str:
    """Net name from a ``(net <code> "<name>")`` child (KiCad 10) or a
    ``(net "<name>")`` child (netlists). The name is the last string atom."""
    found = child(node, "net")
    if isinstance(found, list):
        for item in reversed(found[1:]):
            if isinstance(item, str):
                return item
    return ""


def coords(node: Any, name: str) -> Optional[List[float]]:
    """``(name x y [rot])`` -> [x, y] (or [x, y, rot] if present)."""
    found = child(node, name)
    if isinstance(found, list) and len(found) >= 3:
        x, y = _num(found[1]), _num(found[2])
        if x is not None and y is not None:
            return (
                [x, y, float(found[3])] if len(found) > 3 and _num(found[3]) is not None else [x, y]
            )
    return None


def prop(node: Any, key: str) -> Optional[str]:
    for p in children(node, "property"):
        if len(p) >= 3 and str(p[1]) == key:
            return str(p[2])
    return None


def top_level(node: Any, name: str) -> List[Any]:
    if not isinstance(node, list):
        return []
    return [c for c in node if isinstance(c, list) and head(c) == name]


# ---------------------------------------------------------------------------
# Board parsing
# ---------------------------------------------------------------------------


def _on_board(origin: List[float], at: List[float]) -> List[float]:
    """The board position of a point given relative to a footprint placed at *origin*."""
    angle = math.radians(origin[2] if len(origin) > 2 else 0.0)
    cos, sin = math.cos(angle), math.sin(angle)
    return [origin[0] + at[0] * cos + at[1] * sin, origin[1] - at[0] * sin + at[1] * cos]


def _hull(points: List[List[float]]) -> List[List[float]]:
    """The convex outline around *points* (Andrew's monotone chain)."""

    def half(ordered: List[List[float]]) -> List[List[float]]:
        chain: List[List[float]] = []
        for x, y in ordered:
            while len(chain) > 1:
                (x1, y1), (x2, y2) = chain[-2:]
                if (x2 - x1) * (y - y1) > (y2 - y1) * (x - x1):
                    break
                chain.pop()
            chain.append([x, y])
        return chain[:-1]

    ordered = sorted(points)
    return half(ordered) + half(ordered[::-1])


def _courtyards(footprint: Any) -> Dict[str, List[List[float]]]:
    """Per board side ("F", "B") the convex outline of a part's courtyard, in board mm."""
    origin = coords(footprint, "at")
    points: Dict[str, List[List[float]]] = {}
    for kind in ("fp_line", "fp_rect", "fp_poly", "fp_circle", "fp_arc"):
        for shape in children(footprint, kind):
            layer = str(atom(shape, "layer", 1) or "")
            if not origin or layer not in ("F.CrtYd", "B.CrtYd"):
                continue
            found = [coords(shape, name) for name in ("start", "mid", "end", "center")]
            start, mid, end, center = found
            if kind == "fp_poly":
                pts = [xy[1:3] for xy in children(child(shape, "pts") or [], "xy")]
                local = [[float(x), float(y)] for x, y in pts]
            elif kind == "fp_circle" and center and end:
                radius = math.hypot(end[0] - center[0], end[1] - center[1])
                turns = [math.tau * n / 24 for n in range(24)]
                local = [
                    [center[0] + radius * math.cos(t), center[1] + radius * math.sin(t)]
                    for t in turns
                ]
            elif kind == "fp_rect" and start and end:
                local = [start, [end[0], start[1]], end, [start[0], end[1]]]
            else:
                local = [point for point in (start, mid, end) if point]
            points.setdefault(layer[0], []).extend(_on_board(origin, point) for point in local)
    return {side: _hull(found) for side, found in points.items() if len(found) > 2}


def _outlines_overlap(a: List[List[float]], b: List[List[float]]) -> bool:
    """Do two convex outlines share an area? Touching (within 1 um) is no overlap."""
    for outline in (a, b):
        for (x1, y1), (x2, y2) in zip(outline, outline[1:] + outline[:1]):
            length = math.hypot(x2 - x1, y2 - y1)
            if not length:
                continue
            nx, ny = (y2 - y1) / length, (x1 - x2) / length
            on_a, on_b = ([nx * x + ny * y for x, y in points] for points in (a, b))
            if max(on_a) <= min(on_b) + 0.001 or max(on_b) <= min(on_a) + 0.001:
                return False
    return True


def board_footprints(board: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for fp in top_level(board, "footprint"):
        if len(fp) < 2:
            continue
        pads = []
        for pad in children(fp, "pad"):
            at = coords(pad, "at")
            size_node = child(pad, "size")
            size = None
            if isinstance(size_node, list) and len(size_node) >= 3:
                w, h = _num(size_node[1]), _num(size_node[2])
                if w is not None and h is not None:
                    size = [w, h]
            pads.append(
                {
                    "number": str(pad[1]) if len(pad) > 1 else "",
                    "net": net_name(pad),
                    "type": str(pad[2]) if len(pad) > 2 else "",
                    # Pad (at) is relative to the footprint origin; size is [w, h] mm.
                    "at": at[:2] if at else None,
                    # As stored: the footprint's own angle is included.
                    "angle": at[2] if at and len(at) > 2 else 0.0,
                    "size": size,
                    "layers": [str(layer) for layer in (child(pad, "layers") or [])[1:]],
                }
            )
        out.append(
            {
                "reference": prop(fp, "Reference") or "",
                "value": prop(fp, "Value") or "",
                "lib_id": str(fp[1]),
                "at": coords(fp, "at"),
                "layer": str(atom(fp, "layer", 1) or ""),
                # smd, through_hole, dnp, exclude_from_bom, exclude_from_pos_files, ...
                "attributes": [str(a) for a in (child(fp, "attr") or [])[1:]],
                "pads": pads,
                "courtyards": _courtyards(fp),
            }
        )
    return out


def board_tracks(board: Any) -> List[Dict[str, Any]]:
    out = []
    for seg in top_level(board, "segment"):
        start, end = coords(seg, "start"), coords(seg, "end")
        if start and end:
            out.append(
                {
                    "start": start[:2],
                    "end": end[:2],
                    "width": _num(atom(seg, "width", 1)) or 0.0,
                    "layer": str(atom(seg, "layer", 1) or ""),
                    "net": net_name(seg),
                }
            )
    return out


def board_outline(board: Any) -> Dict[str, Any]:
    """Edge.Cuts outline as a point list (mm), or {'found': False}."""
    for poly in top_level(board, "gr_poly"):
        if str(atom(poly, "layer", 1) or "") != "Edge.Cuts":
            continue
        pts_node = child(poly, "pts")
        pts = []
        for xy in children(pts_node or [], "xy"):
            if len(xy) >= 3 and _num(xy[1]) is not None and _num(xy[2]) is not None:
                px, py = float(xy[1]), float(xy[2])
                pts.append([px, py])
        if len(pts) >= 3:
            return {
                "found": True,
                "kind": "gr_poly",
                "points": pts,
                "closed": pts[0] == pts[-1],
                "bbox": [
                    min(p[0] for p in pts),
                    min(p[1] for p in pts),
                    max(p[0] for p in pts),
                    max(p[1] for p in pts),
                ],
            }
    for rect in top_level(board, "gr_rect"):
        if str(atom(rect, "layer", 1) or "") != "Edge.Cuts":
            continue
        s, e = coords(rect, "start"), coords(rect, "end")
        if s and e:
            return {
                "found": True,
                "kind": "gr_rect",
                "points": [[s[0], s[1]], [e[0], s[1]], [e[0], e[1]], [s[0], e[1]]],
                "closed": True,
                "bbox": [min(s[0], e[0]), min(s[1], e[1]), max(s[0], e[0]), max(s[1], e[1])],
            }
    # KiCad 10 writes many outlines (rounded rectangles, arbitrary shapes) as
    # chains of gr_line / gr_arc on Edge.Cuts instead of a single gr_poly.
    chain: List[List[float]] = []
    for item in board:
        if not isinstance(item, list) or head(item) not in ("gr_line", "gr_arc"):
            continue
        if str(atom(item, "layer", 1) or "") != "Edge.Cuts":
            continue
        for child_name in ("start", "mid", "end"):
            pt = coords(item, child_name)
            if pt:
                chain.append(pt[:2])
    if len(chain) >= 2:
        return {
            "found": True,
            "kind": "gr_line_chain",
            "points": chain,
            "closed": chain[0] == chain[-1],
            "bbox": [
                min(p[0] for p in chain),
                min(p[1] for p in chain),
                max(p[0] for p in chain),
                max(p[1] for p in chain),
            ],
        }
    return {"found": False}


def board_zone_count(board: Any) -> int:
    return len(top_level(board, "zone"))


def board_zones(board: Any) -> List[Dict[str, Any]]:
    """Zones as {net, layers} — a net present here may be poured, not tracked."""
    out = []
    for zone in top_level(board, "zone"):
        layers = [str(item) for item in child(zone, "layers") or []]
        out.append({"net": net_name(zone), "layers": layers})
    return out


def _is_hidden(text: Any) -> bool:
    """KiCad 8 and later write (hide yes), older files a bare hide."""
    flag = child(text, "hide")
    if flag is not None:
        return len(flag) < 2 or str(flag[1]) != "no"
    return any(isinstance(item, sexpdata.Symbol) and str(item) == "hide" for item in text[1:])


def board_silk_texts(board: Any) -> List[Dict[str, Any]]:
    """Positions of the visible silkscreen texts of all parts, in absolute mm.

    Covers ``fp_text`` elements and the properties (Reference, Value, ...) placed
    on a ``*.SilkS`` layer.
    """
    out = []
    for fp in top_level(board, "footprint"):
        origin = coords(fp, "at")
        if len(fp) < 2 or not origin:
            continue
        reference = prop(fp, "Reference") or ""
        for kind, value in (("fp_text", 1), ("property", 2)):
            for text in children(fp, kind):
                layer = str(atom(text, "layer", 1) or "")
                at = coords(text, "at")
                if not layer.endswith("SilkS") or not at or len(text) <= value or _is_hidden(text):
                    continue
                name = str(text[value])
                out.append(
                    {
                        "text": reference if name == "${REFERENCE}" else name,
                        "layer": layer,
                        "kind": kind,
                        "reference": reference,
                        "at": _on_board(origin, at),
                    }
                )
    return out


def schematic_components(sch: Any) -> List[Dict[str, Any]]:
    out = []
    for sym in top_level(sch, "symbol"):
        lib_id = str(atom(sym, "lib_id", 1) or "")
        if not lib_id:
            continue
        out.append(
            {
                "lib_id": lib_id,
                "reference": prop(sym, "Reference") or "",
                "value": prop(sym, "Value") or "",
                "footprint": prop(sym, "Footprint") or "",
                "at": coords(sym, "at"),
            }
        )
    return out


def project_parts(schematic_path: Path) -> List[Dict[str, Any]]:
    """The parts of a schematic with all its sub-sheets, as the board should have them.

    A sheet used twice gives its parts twice, each with the reference it has there.
    Supply symbols and parts marked as not on the board are left out.
    """
    root = Path(schematic_path)
    out = []
    for sheet in sheet_tree(root):
        paths = ["/" + "/".join(chain) for chain in sheet_chains(root, sheet)] or [""]
        for symbol in top_level(parse_sexp(sheet), "symbol"):
            if str(atom(symbol, "on_board", 1) or "yes") == "no":
                continue
            names = {
                str(use[1]): str(atom(use, "reference", 1) or "")
                for project in children(child(symbol, "instances") or [], "project")
                for use in children(project, "path")
                if len(use) > 1
            }
            for part in schematic_components([None, symbol]):
                for path in paths:
                    reference = names.get(path) or part["reference"]
                    if reference and not reference.startswith("#"):
                        out.append({**part, "reference": reference})
    return out


def schematic_labels(sch: Any) -> List[Dict[str, Any]]:
    out = []
    for kind in ("label", "global_label", "hierarchical_label"):
        for lab in top_level(sch, kind):
            if len(lab) >= 2:
                out.append({"kind": kind, "name": str(lab[1])})
    return out


# ---------------------------------------------------------------------------
# Snapshot diff
# ---------------------------------------------------------------------------


def _file_hash(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _index_tree(root: Path, exclude: Tuple[str, ...] = ("snapshots", ".git")) -> Dict[str, str]:
    index: Dict[str, str] = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file() and not any(part in exclude for part in path.relative_to(root).parts):
            index[str(path.relative_to(root))] = _file_hash(path)
    return index


def _board_summary(path: Path) -> Dict[str, Any]:
    try:
        fps = board_footprints(parse_sexp(path))
    except Exception as exc:  # noqa: BLE001 - diff reports, never crashes
        return {"error": str(exc)}
    return {
        fp["reference"]: {"value": fp["value"], "lib_id": fp["lib_id"], "at": fp["at"]}
        for fp in fps
        if fp["reference"]
    }


def _schematic_summary(path: Path) -> Dict[str, Any]:
    try:
        comps = schematic_components(parse_sexp(path))
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {
        c["reference"]: {"value": c["value"], "lib_id": c["lib_id"], "footprint": c["footprint"]}
        for c in comps
        if c["reference"]
    }


def _diff_by_key(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    added = {k: b[k] for k in sorted(set(b) - set(a))}
    removed = {k: a[k] for k in sorted(set(a) - set(b))}
    changed = {k: {"from": a[k], "to": b[k]} for k in sorted(set(a) & set(b)) if a[k] != b[k]}
    return {"added": added, "removed": removed, "changed": changed}


def diff_snapshot_dirs(a: Path, b: Path) -> Dict[str, Any]:
    a, b = Path(a), Path(b)
    if not a.is_dir() or not b.is_dir():
        return {
            "success": False,
            "message": "Both snapshot paths must be directories",
            "coverage": {"a_exists": a.is_dir(), "b_exists": b.is_dir()},
        }
    ia, ib = _index_tree(a), _index_tree(b)
    result: Dict[str, Any] = {
        "success": True,
        "added_files": sorted(set(ib) - set(ia)),
        "removed_files": sorted(set(ia) - set(ib)),
        "modified_files": sorted(k for k in set(ia) & set(ib) if ia[k] != ib[k]),
        "coverage": {"a_files": len(ia), "b_files": len(ib)},
    }
    boards = [p for p in set(ia) & set(ib) if p.endswith(".kicad_pcb")]
    if boards:
        name = sorted(boards)[0]
        result["board"] = {
            "file": name,
            **_diff_by_key(_board_summary(a / name), _board_summary(b / name)),
        }
    schs = [p for p in set(ia) & set(ib) if p.endswith(".kicad_sch")]
    if schs:
        name = sorted(schs)[0]
        result["schematic"] = {
            "file": name,
            **_diff_by_key(_schematic_summary(a / name), _schematic_summary(b / name)),
        }
    return result


# ---------------------------------------------------------------------------
# Placement scoring (heuristic, labelled)
# ---------------------------------------------------------------------------


def _bbox_contains(outer: List[float], point: List[float]) -> bool:
    return outer[0] <= point[0] <= outer[2] and outer[1] <= point[1] <= outer[3]


def score_placement(board_path: Path) -> Dict[str, Any]:
    board = parse_sexp(board_path)
    fps = board_footprints(board)
    outline = board_outline(board)
    deductions: List[Dict[str, Any]] = []
    score = 100.0

    def deduct(points: float, kind: str, detail: str, refs: List[str]) -> None:
        nonlocal score
        score -= points
        deductions.append({"points": points, "kind": kind, "detail": detail, "references": refs})

    if not outline["found"]:
        deduct(
            25, "outline_missing", "No Edge.Cuts outline found; containment cannot be proven.", []
        )
    else:
        for fp in fps:
            if fp["at"] and not _bbox_contains(outline["bbox"], fp["at"][:2]):
                deduct(
                    8,
                    "outside_outline",
                    f"{fp['reference']} at {fp['at'][:2]} is outside the outline bounding box.",
                    [fp["reference"]],
                )

    with_courtyard = [fp for fp in fps if fp["courtyards"]]
    for i, a in enumerate(with_courtyard):
        for b in with_courtyard[i + 1 :]:
            sides = set(a["courtyards"]) & set(b["courtyards"])
            if any(_outlines_overlap(a["courtyards"][s], b["courtyards"][s]) for s in sides):
                deduct(
                    6,
                    "courtyard_overlap",
                    f"Courtyards overlap: {a['reference']} and {b['reference']} "
                    "(measured with the convex outline of each courtyard).",
                    [a["reference"], b["reference"]],
                )

    # Decoupling heuristic: a capacitor whose pads touch a power net and GND
    # should sit near a non-capacitor footprint that also touches that net.
    def pad_nets(fp: Dict[str, Any]) -> set:
        return {p["net"] for p in fp["pads"] if p["net"]}

    for fp in fps:
        if not CAP_VALUE_RE.match(fp["value"].strip()) or not fp["at"]:
            continue
        power = {
            n
            for n in pad_nets(fp)
            if POWER_NET_RE.match(n) and n.upper() not in ("GND", "DGND", "AGND")
        }
        if not power or "GND" not in pad_nets(fp):
            continue
        nearest = None
        for other in fps:
            if other is fp or not other["at"] or CAP_VALUE_RE.match(other["value"].strip()):
                continue
            if pad_nets(other) & power:
                dist = math.hypot(fp["at"][0] - other["at"][0], fp["at"][1] - other["at"][1])
                nearest = dist if nearest is None else min(nearest, dist)
        if nearest is not None and nearest > 5.0:
            deduct(
                4,
                "decoupling_distance",
                f"{fp['reference']} ({fp['value']}) is {nearest:.1f} mm from the nearest "
                f"footprint on {sorted(power)}; decoupling caps belong within ~5 mm.",
                [fp["reference"]],
            )

    return {
        "success": True,
        "score": max(0, round(score)),
        "verdict": "pass" if score >= 80 else "review" if score >= 50 else "poor",
        "deductions": deductions,
        "coverage": {
            "footprints": len(fps),
            "with_courtyard": len(with_courtyard),
            "outline_found": outline["found"],
            "note": "Courtyards are compared by their convex outlines, decoupling by the "
            "distance between part origins; DRC remains the authoritative check.",
        },
    }


# ---------------------------------------------------------------------------
# Schematic <-> board sync audit
# ---------------------------------------------------------------------------


def audit_sync(schematic_path: Path, board_path: Path) -> Dict[str, Any]:
    board = board_footprints(parse_sexp(board_path))
    sch_by_ref = {part["reference"]: part for part in project_parts(schematic_path)}
    board_by_ref = {fp["reference"]: fp for fp in board if fp["reference"]}
    # Tooling holes, logos: the board says itself that the schematic does not have them.
    board_only = {ref for ref, fp in board_by_ref.items() if "board_only" in fp["attributes"]}
    mismatch, unplaced = [], []
    for ref, comp in sch_by_ref.items():
        fp = board_by_ref.get(ref)
        if fp is None:
            continue
        if comp["footprint"] and fp["lib_id"] and comp["footprint"] != fp["lib_id"]:
            mismatch.append(
                {
                    "reference": ref,
                    "schematic_footprint": comp["footprint"],
                    "board_footprint": fp["lib_id"],
                }
            )
        if not fp["at"]:
            unplaced.append(ref)
    return {
        "success": True,
        "only_in_schematic": sorted(set(sch_by_ref) - set(board_by_ref)),
        "only_on_board": sorted(set(board_by_ref) - set(sch_by_ref) - board_only),
        "footprint_mismatches": mismatch,
        "unplaced_on_board": sorted(unplaced),
        "coverage": {
            "schematic_components": len(sch_by_ref),
            "board_footprints": len(board_by_ref),
        },
    }


# ---------------------------------------------------------------------------
# Differential-pair skew
# ---------------------------------------------------------------------------


def _net_lengths(board_path: Path) -> Dict[str, Dict[str, Any]]:
    tracks = board_tracks(parse_sexp(board_path))
    lengths: Dict[str, Dict[str, Any]] = {}
    for t in tracks:
        entry = lengths.setdefault(t["net"], {"length_mm": 0.0, "segments": 0, "layers": set()})
        entry["length_mm"] += math.hypot(t["end"][0] - t["start"][0], t["end"][1] - t["start"][1])
        entry["segments"] += 1
        entry["layers"].add(t["layer"])
    for entry in lengths.values():
        entry["length_mm"] = round(entry["length_mm"], 4)
        entry["layers"] = sorted(entry["layers"])
    return lengths


def measure_pair_skew(
    board_path: Path, net_a: Optional[str] = None, net_b: Optional[str] = None
) -> Dict[str, Any]:
    lengths = _net_lengths(board_path)
    if net_a and net_b:
        if net_a not in lengths or net_b not in lengths:
            return {
                "success": False,
                "message": f"Net(s) not routed: {net_a!r} present={net_a in lengths}, {net_b!r} present={net_b in lengths}",
            }
        la, lb = lengths[net_a]["length_mm"], lengths[net_b]["length_mm"]
        return {
            "success": True,
            "net_a": net_a,
            "net_b": net_b,
            "length_a_mm": la,
            "length_b_mm": lb,
            "skew_mm": round(abs(la - lb), 4),
            "coverage": {"tracked_nets": len(lengths)},
        }
    pairs = []
    for net in sorted(lengths):
        for suffix in ("_P", "_+", "P"):
            if net.endswith(suffix):
                partner = net[: -len(suffix)] + ("_N" if suffix in ("_P", "P") else "_-")
                if partner in lengths:
                    la, lb = lengths[net]["length_mm"], lengths[partner]["length_mm"]
                    pairs.append(
                        {
                            "net_a": net,
                            "net_b": partner,
                            "length_a_mm": la,
                            "length_b_mm": lb,
                            "skew_mm": round(abs(la - lb), 4),
                        }
                    )
                break
    return {"success": True, "pairs": pairs, "coverage": {"tracked_nets": len(lengths)}}


# ---------------------------------------------------------------------------
# Trace sizing (IPC-2221 minimum cross-section) and impedance (Wheeler)
# ---------------------------------------------------------------------------

COPPER_THICKNESS_MM = {0.5: 0.0175, 1.0: 0.035, 2.0: 0.070}


def calculate_trace_width(
    current_a: float,
    copper_oz: float,
    temp_rise_c: float = 20.0,
    layer: str = "internal",
    safety_factor: float = 1.0,
) -> Dict[str, Any]:
    if current_a <= 0 or copper_oz not in COPPER_THICKNESS_MM or temp_rise_c <= 0:
        return {
            "success": False,
            "message": "current_a and temp_rise_c must be > 0 and copper_oz must be 0.5, 1.0 or 2.0",
        }
    # IPC-2221 curve fit (IPC-D-275 descent): I = k * dT^0.44 * A^0.725,
    # A in square mils, k = 0.048 external / 0.024 internal. Inverted here.
    k = 0.048 if layer == "external" else 0.024
    area_mil2 = (current_a / (k * temp_rise_c**0.44)) ** (1.0 / 0.725) * safety_factor
    thickness_mil = COPPER_THICKNESS_MM[copper_oz] / 0.0254
    width_mil = area_mil2 / thickness_mil
    return {
        "success": True,
        "current_a": current_a,
        "copper_oz": copper_oz,
        "temp_rise_c": temp_rise_c,
        "layer": layer,
        "safety_factor": safety_factor,
        "min_area_mil2": round(area_mil2, 3),
        "min_width_mm": round(width_mil * 0.0254, 4),
        "model": "IPC-2221 curve fit I = k*dT^0.44*A^0.725 (k=0.048 external, 0.024 internal; "
        "A in square mils). Minimums only — IPC-2221's internal model is the 1950s "
        "free-air chart; prefer IPC-2152 optimisation for power pours and derate for "
        "high ambient or poor airflow.",
    }


def estimate_impedance(
    layer_type: str,
    dielectric_height_mm: float,
    er: float,
    width_mm: float,
    copper_thickness_mm: float = 0.035,
    gap_mm: Optional[float] = None,
) -> Dict[str, Any]:
    if dielectric_height_mm <= 0 or er <= 1 or width_mm <= 0:
        return {
            "success": False,
            "message": "dielectric_height_mm and width_mm must be > 0 and er > 1",
        }
    h, w, t, er = dielectric_height_mm, width_mm, copper_thickness_mm, er
    u = w / h
    # Hammerstad thick-conductor width correction: use w_eff in Z0.
    if u <= 1:
        delta_w = (t / math.pi) * math.log(1 + t / h)
    else:
        delta_w = (t / math.pi) * (1 + math.log(2 * math.pi * w / t))
    w_eff = w + delta_w
    if layer_type == "microstrip":
        if u <= 1:
            eps_eff = (er + 1) / 2 + (er - 1) / 2 * ((1 + 12 / u) ** -0.5 + 0.04 * (1 - u) ** 2)
            z0 = 87 / math.sqrt(eps_eff + 1.41) * math.log(5.98 * h / (0.8 * w_eff + t))
        else:
            eps_eff = (er + 1) / 2 + (er - 1) / 2 * (1 + 12 / u) ** -0.5
            z0 = 377 / (
                math.sqrt(eps_eff)
                * (w_eff / h)
                * (1 + (2 * h / (math.pi * w_eff)) * math.log(4 * math.pi * w_eff / (0.8 * h + t)))
            )
        result = {"z0_ohm": round(z0, 2), "effective_er": round(eps_eff, 3)}
        if gap_mm:
            result["edge_gap_mm"] = gap_mm
            result["note"] = (
                "Single-ended microstrip. For diff pairs, gap affects Zdiff materially; this tool does not compute differential impedance."
            )
    elif layer_type == "stripline":
        # Centered conductor, h = top-to-bottom plane distance (Wikipedia /
        # Steer closed form): Z = (30*pi/sqrt(er)) * (1-T)/(W_eff + Cf),
        # with W = w/h, T = t/h. Valid for T < 0.025 in the simplified form;
        # the full Cf form is used here, so thick conductors are handled.
        W, T = w / h, t / h
        if T >= 1.0:
            return {
                "success": False,
                "message": "Conductor thickness must be less than the plane spacing",
            }
        cf = (2 / math.pi) * math.log(1 / (1 - T) + 1) - (T / math.pi) * math.log(
            1 / (1 - T) ** 2 - 1
        )
        w_eff = W - (0.35 - W) ** 2 / (1 + 12 * T) if W < 0.35 else W
        z0 = (30 * math.pi / math.sqrt(er)) * (1 - T) / (w_eff + cf)
        result = {
            "z0_ohm": round(z0, 2),
            "effective_er": round(er, 3),
            "note": "Centered stripline; dielectric_height_mm is the top-to-bottom plane "
            "spacing. Asymmetric or offset conductors are not modelled.",
        }
    else:
        return {"success": False, "message": "layer_type must be 'microstrip' or 'stripline'"}
    out: Dict[str, Any] = {
        "success": True,
        "layer_type": layer_type,
        "dielectric_height_mm": h,
        "er": er,
        "width_mm": w,
        "copper_thickness_mm": t,
        "model": "Wheeler's equations (Hammerstad-corrected microstrip). No solder-mask or "
        "via correction; expect ±10% vs. measured — verify with a field solver for high-speed work.",
    }
    out.update(result)  # type: ignore[arg-type]
    return out


# ---------------------------------------------------------------------------
# Circuit patterns (plans, not writes — instantiate via batch_add_and_connect)
# ---------------------------------------------------------------------------

PATTERNS: Dict[str, Dict[str, Any]] = {
    "decoupling": {
        "description": "100 nF ceramic + 10 uF bulk per IC power pin, close to the IC.",
        "components": [
            {
                "role": "C_100n",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "100n",
                "footprint": "Capacitor_SMD:C_0402_1005Metric",
            },
            {
                "role": "C_10u",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "10u",
                "footprint": "Capacitor_SMD:C_0805_2012Metric",
            },
        ],
        "wiring": [
            {"role": "C_100n", "pin": "1", "net": "power"},
            {"role": "C_100n", "pin": "2", "net": "ground"},
            {"role": "C_10u", "pin": "1", "net": "power"},
            {"role": "C_10u", "pin": "2", "net": "ground"},
        ],
        "connections": [
            "C100n pin1 -> power net (power symbol)",
            "C100n pin2 -> GND",
            "C10u pin1 -> power net",
            "C10u pin2 -> GND",
        ],
        "notes": [
            "Place the 100 nF cap closest to the power pin; keep the loop short.",
            "One pair per power pin.",
        ],
    },
    "i2c_bus": {
        "description": "I2C bus with pull-ups to the rail.",
        "components": [
            {
                "role": "R_SCL",
                "lib_id": "Device:R",
                "reference": "R?",
                "value": "4.7k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
            },
            {
                "role": "R_SDA",
                "lib_id": "Device:R",
                "reference": "R?",
                "value": "4.7k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
            },
        ],
        "wiring": [
            {"role": "R_SCL", "pin": "1", "net": "SCL"},
            {"role": "R_SCL", "pin": "2", "net": "power"},
            {"role": "R_SDA", "pin": "1", "net": "SDA"},
            {"role": "R_SDA", "pin": "2", "net": "power"},
        ],
        "connections": [
            "R_SCL pin1 -> SCL",
            "R_SCL pin2 -> +3V3 (power symbol)",
            "R_SDA pin1 -> SDA",
            "R_SDA pin2 -> +3V3 (power symbol)",
        ],
        "notes": [
            "One pull-up set per bus, not per device.",
            "Use 2.2k for fast mode, 1k for fast-plus.",
        ],
    },
    "crystal": {
        "description": "Crystal with load capacitors for an MCU oscillator.",
        "components": [
            {
                "role": "Y",
                "lib_id": "Device:Crystal",
                "reference": "Y?",
                "value": "16.000 MHz",
                "footprint": "Crystal_Oscillator_SMD:Crystal_SMD_LC_FRE_3255",
            },
            {
                "role": "C_XI",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "12p",
                "footprint": "Capacitor_SMD:C_0402_1005Metric",
            },
            {
                "role": "C_XO",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "12p",
                "footprint": "Capacitor_SMD:C_0402_1005Metric",
            },
        ],
        "wiring": [
            {"role": "Y", "pin": "1", "net": "XI"},
            {"role": "Y", "pin": "2", "net": "XO"},
            {"role": "C_XI", "pin": "1", "net": "XI"},
            {"role": "C_XI", "pin": "2", "net": "ground"},
            {"role": "C_XO", "pin": "1", "net": "XO"},
            {"role": "C_XO", "pin": "2", "net": "ground"},
        ],
        "connections": ["Y pin1 -> XI", "Y pin2 -> XO", "C1 -> XI to GND", "C2 -> XO to GND"],
        "notes": ["CL = (C1*C2)/(C1+C2) + Cstray (~3-5 pF). Verify against the crystal datasheet."],
    },
    "ldo_power": {
        "description": "Generic LDO regulator power stage (schematic skeleton; pick a real MPN first).",
        "components": [
            {
                "role": "U",
                "lib_id": "Regulator_Linear:LDO_3",
                "reference": "U?",
                "value": "<LDO MPN>",
                "footprint": "<per MPN datasheet>",
            },
            {
                "role": "C_in",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "1u",
                "footprint": "Capacitor_SMD:C_0805_2012Metric",
            },
            {
                "role": "C_out",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "1u",
                "footprint": "Capacitor_SMD:C_0805_2012Metric",
            },
        ],
        "wiring": [
            {"role": "U", "pin": "1", "net": "VIN"},
            {"role": "U", "pin": "2", "net": "ground"},
            {"role": "U", "pin": "3", "net": "VOUT"},
            {"role": "U", "pin": "4", "net": "VIN"},
            {"role": "C_in", "pin": "1", "net": "VIN"},
            {"role": "C_in", "pin": "2", "net": "ground"},
            {"role": "C_out", "pin": "1", "net": "VOUT"},
            {"role": "C_out", "pin": "2", "net": "ground"},
        ],
        "connections": [
            "U VIN -> input rail",
            "U GND -> GND",
            "U EN -> VIN (or enable net)",
            "C_in -> VIN to GND",
            "C_out -> VOUT to GND",
        ],
        "notes": [
            "Verify input/output capacitor type (ceramic ESR) and stability in the LDO datasheet.",
            "Confirm the pin map for the exact MPN/package before placing.",
            "Pin numbers in wiring are placeholders for Regulator_Linear:LDO_3; check the real symbol.",
        ],
    },
    "reset_pullup": {
        "description": "MCU reset line: 10k pull-up to the rail plus 100nF to ground.",
        "components": [
            {
                "role": "R_RST",
                "lib_id": "Device:R",
                "reference": "R?",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
            },
            {
                "role": "C_RST",
                "lib_id": "Device:C",
                "reference": "C?",
                "value": "100n",
                "footprint": "Capacitor_SMD:C_0402_1005Metric",
            },
        ],
        "wiring": [
            {"role": "R_RST", "pin": "1", "net": "RST"},
            {"role": "R_RST", "pin": "2", "net": "power"},
            {"role": "C_RST", "pin": "1", "net": "RST"},
            {"role": "C_RST", "pin": "2", "net": "ground"},
        ],
        "connections": ["R pin1 -> RST", "R pin2 -> power rail", "C pin1 -> RST", "C pin2 -> GND"],
        "notes": [
            "10k to the rail is the usual default; some MCUs need an external supervisor instead."
        ],
    },
    "led_series": {
        "description": "LED with series resistor. Size R from (VCC - Vf) / If before applying.",
        "components": [
            {
                "role": "D",
                "lib_id": "Device:LED",
                "reference": "D?",
                "value": "LED",
                "footprint": "LED_SMD:LED_0603_1608Metric",
            },
            {
                "role": "R_LED",
                "lib_id": "Device:R",
                "reference": "R?",
                "value": "330",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
            },
        ],
        "wiring": [
            {"role": "D", "pin": "1", "net": "LED_ANODE"},
            {"role": "D", "pin": "2", "net": "ground"},
            {"role": "R_LED", "pin": "1", "net": "power"},
            {"role": "R_LED", "pin": "2", "net": "LED_ANODE"},
        ],
        "connections": ["R pin1 -> power rail", "R pin2 -> LED anode", "LED cathode -> GND"],
        "notes": ["330 ohm assumes ~3.3V rail and ~2.0V Vf at 10 mA. Recalculate for your LED."],
    },
    "gpio_pullup": {
        "description": "10k pull-up on an input GPIO (open-drain / floating input).",
        "components": [
            {
                "role": "R_GPIO",
                "lib_id": "Device:R",
                "reference": "R?",
                "value": "10k",
                "footprint": "Resistor_SMD:R_0603_1608Metric",
            },
        ],
        "wiring": [
            {"role": "R_GPIO", "pin": "1", "net": "GPIO"},
            {"role": "R_GPIO", "pin": "2", "net": "power"},
        ],
        "connections": ["R pin1 -> GPIO", "R pin2 -> power rail"],
        "notes": [
            "Only one pull-up per net. If the MCU has an internal pull-up, this may be redundant."
        ],
    },
}


def list_patterns() -> Dict[str, Any]:
    return {
        "success": True,
        "patterns": [{"name": k, "description": v["description"]} for k, v in PATTERNS.items()],
    }


def get_pattern(name: str) -> Dict[str, Any]:
    if name not in PATTERNS:
        return {
            "success": False,
            "message": f"Unknown pattern {name!r}. Available: {sorted(PATTERNS)}",
        }
    return {
        "success": True,
        "name": name,
        **copy.deepcopy(PATTERNS[name]),
        "how_to_instantiate": "Use plan_pattern_instantiation for a concrete batch_add_and_connect "
        "plan, or place with batch_add_components and wire with "
        "batch_connect / batch_add_and_connect. Confirm every lib_id with "
        "search_symbols first.",
    }


# ---------------------------------------------------------------------------
# BOM auditing
# ---------------------------------------------------------------------------


def parse_bom_csv(path: Path) -> Dict[str, Any]:
    with Path(path).open(newline="", encoding="utf-8-sig", errors="replace") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            return {"success": False, "message": "BOM CSV has no header row"}
        key = {str(f).strip().lower(): f for f in reader.fieldnames}

        def pick(row: Dict[str, Any], *names: str) -> str:
            for name in names:
                field = key.get(name.lower())
                if field and row.get(field):
                    return str(row[field]).strip()
            return ""

        rows = []
        for row in reader:
            if not any(str(v).strip() for v in row.values()):
                continue
            rows.append(
                {
                    "designator": pick(row, "Designator", "Reference", "Ref", "Refs"),
                    "value": pick(row, "Value", "Part"),
                    "footprint": pick(row, "Footprint", "Package"),
                    "lcsc": pick(row, "LCSC", "LCSC Part #", "LCSC Number", "Manufacturer Part #"),
                    "quantity": pick(row, "Quantity", "Qty"),
                }
            )
    return {"success": True, "rows": rows, "columns": reader.fieldnames}


def audit_bom_rows(
    rows: List[Dict[str, Any]], lookup: Optional[Any] = None, quantity: int = 1
) -> Dict[str, Any]:
    issues: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    total_cost = 0.0
    priced = 0
    for row in rows:
        ref = row.get("designator", "")
        if not ref:
            issues.append({"kind": "missing_designator", "row": row})
            continue
        seen[ref] = seen.get(ref, 0) + 1
        if not row.get("footprint"):
            issues.append({"kind": "missing_footprint", "reference": ref})
        if not row.get("lcsc"):
            issues.append(
                {
                    "kind": "missing_lcsc",
                    "reference": ref,
                    "detail": "Cannot verify JLCPCB stock/price without an LCSC number.",
                }
            )
        elif lookup is not None:
            info = lookup(row["lcsc"])
            if info is None:
                issues.append({"kind": "lcsc_not_found", "reference": ref, "lcsc": row["lcsc"]})
            else:
                if info.get("stock", 0) <= 0:
                    issues.append({"kind": "out_of_stock", "reference": ref, "lcsc": row["lcsc"]})
                if str(info.get("library_type", "")).lower() == "extended":
                    issues.append(
                        {
                            "kind": "extended_part",
                            "reference": ref,
                            "lcsc": row["lcsc"],
                            "detail": "Extended parts incur JLCPCB assembly setup fees.",
                        }
                    )
                breaks = info.get("price_breaks") or []
                if breaks:
                    try:
                        price = float(breaks[0].get("price", 0))
                    except (TypeError, ValueError, AttributeError):
                        price = 0.0
                    if price > 0:
                        total_cost += price * quantity
                        priced += 1
    duplicates = [ref for ref, count in seen.items() if count > 1]
    if duplicates:
        issues.append({"kind": "duplicate_designators", "references": duplicates})
    return {
        "success": True,
        "rows_checked": len(rows),
        "issues": issues,
        "estimated_component_cost_usd": round(total_cost, 2) if lookup is not None else None,
        "quantity_assumed": quantity,
        "coverage": {
            "lcsc_lookup": (
                "available" if lookup is not None else "unavailable (pass the local JLCDB)"
            ),
            "priced_rows": priced,
            "note": "Cost uses the first price break only and excludes assembly, shipping and taxes.",
        },
    }


# ---------------------------------------------------------------------------
# Panelization
# ---------------------------------------------------------------------------


def plan_panel(
    board_path: Path, cols: int, rows: int, rail_width_mm: float = 5.0, spacing_mm: float = 3.0
) -> Dict[str, Any]:
    outline = board_outline(parse_sexp(board_path))
    if not outline["found"]:
        return {"success": False, "message": "No Edge.Cuts outline found; cannot plan a panel."}
    if cols < 1 or rows < 1:
        return {"success": False, "message": "cols and rows must be >= 1"}
    bx, by, bw, bh = (
        outline["bbox"][0],
        outline["bbox"][1],
        outline["bbox"][2] - outline["bbox"][0],
        outline["bbox"][3] - outline["bbox"][1],
    )
    panel_w = cols * bw + (cols - 1) * spacing_mm + 2 * rail_width_mm
    panel_h = rows * bh + (rows - 1) * spacing_mm + 2 * rail_width_mm
    return {
        "success": True,
        "board_mm": [round(bw, 3), round(bh, 3)],
        "cols": cols,
        "rows": rows,
        "copies": cols * rows,
        "rail_width_mm": rail_width_mm,
        "spacing_mm": spacing_mm,
        "panel_mm": [round(panel_w, 3), round(panel_h, 3)],
        "origin_offset_mm": [round(rail_width_mm - bx, 3), round(rail_width_mm - by, 3)],
        "coverage": {"outline_kind": outline["kind"]},
    }


def _shift_point(node: Any, dx: float, dy: float) -> None:
    if (
        isinstance(node, list)
        and len(node) >= 3
        and _num(node[1]) is not None
        and _num(node[2]) is not None
    ):
        node[1] = round(float(node[1]) + dx, 4)
        node[2] = round(float(node[2]) + dy, 4)


def _transform_top_level(node: Any, dx: float, dy: float, in_footprint: bool = False) -> None:
    """Shift absolute geometry of one top-level item. Pad (at) inside a
    footprint is relative to the footprint origin, so only the footprint's
    own (at) child is shifted, not nested (at) nodes."""
    if not isinstance(node, list) or not node:
        return
    head_name = head(node)
    if head_name in ("segment", "gr_line", "gr_rect", "gr_arc", "gr_circle"):
        for child_name in ("start", "end", "center", "mid"):
            found = child(node, child_name)
            if found is not None:
                _shift_point(found, dx, dy)
    elif head_name == "gr_poly":
        pts_node = child(node, "pts")
        if pts_node is not None:
            for xy in children(pts_node, "xy"):
                _shift_point(xy, dx, dy)
    elif head_name == "footprint" and not in_footprint:
        found = child(node, "at")
        if found is not None:
            _shift_point(found, dx, dy)


def generate_panel_pcb(
    board_path: Path,
    output_path: Path,
    cols: int,
    rows: int,
    rail_width_mm: float = 5.0,
    spacing_mm: float = 3.0,
) -> Dict[str, Any]:
    plan = plan_panel(board_path, cols, rows, rail_width_mm, spacing_mm)
    if not plan["success"]:
        return plan
    from utils.sexpr_format import dumps as kicad_dumps

    board = parse_sexp(board_path)
    source = [copy.deepcopy(c) for c in board[1:] if isinstance(c, list) and head(c) != "zone"]
    skipped_zones = len(top_level(board, "zone"))
    bx, by = board_outline(board)["bbox"][:2]
    bw = board_outline(board)["bbox"][2] - bx
    bh = board_outline(board)["bbox"][3] - by
    header = [board[0]] if board else ["kicad_pcb"]
    copies = []
    for r in range(rows):
        for c in range(cols):
            dx = rail_width_mm - bx + c * (bw + spacing_mm)
            dy = rail_width_mm - by + r * (bh + spacing_mm)
            for item in copy.deepcopy(source):
                _transform_top_level(item, dx, dy)
                copies.append(item)
    # A fresh general block keeps the panel honest about being a panel.
    general = child(board, "general") or ["general"]
    new_board = header + [copy.deepcopy(general)] + copies
    Path(output_path).write_text(kicad_dumps(new_board), encoding="utf-8", newline="\n")
    return {
        "success": True,
        "output": str(output_path),
        "plan": plan,
        "copies_written": len(copies) // max(1, len(source)) if source else 0,
        "skipped_zones": skipped_zones,
        "warnings": (
            ["Zones were not duplicated; re-create copper pours on the panel and run refill_zones."]
            if skipped_zones
            else []
        ),
    }


# ---------------------------------------------------------------------------
# LTspice .raw parser
# ---------------------------------------------------------------------------


def parse_ltspice_raw(path: Path) -> Dict[str, Any]:
    raw = Path(path).read_bytes()
    # Header is ASCII lines terminated by a line starting with "Binary:".
    split_at = raw.find(b"Binary:")
    if split_at == -1:
        return {
            "success": False,
            "message": "Not an LTspice binary .raw file (no Binary: header line)",
        }
    header_text = raw[:split_at].decode("ascii", errors="replace")
    lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    if len(lines) < 3 or not lines[0].startswith("Title:"):
        return {"success": False, "message": "Unrecognised .raw header"}
    try:
        nvars = int(lines[1].split("=")[1])
    except (IndexError, ValueError):
        return {"success": False, "message": "Cannot read variable count from .raw header"}
    var_names: List[str] = []
    for ln in lines[2 : 2 + nvars]:
        parts = ln.split(None, 1)
        if len(parts) == 2:
            var_names.append(parts[1].strip())
    body = raw[raw.find(b"\n", split_at) + 1 :]
    count = len(body) // (8 * max(1, nvars))
    if count == 0:
        return {"success": False, "message": "No data samples in .raw file"}
    values: Dict[str, List[float]] = {name: [] for name in var_names}
    for sample in range(count):
        offset = sample * 8 * nvars
        for vi, name in enumerate(var_names):
            values[name].append(struct.unpack_from("<d", body, offset + vi * 8)[0])
    summary = {}
    for name, series in values.items():
        if series:
            summary[name] = {
                "first": series[0],
                "last": series[-1],
                "min": min(series),
                "max": max(series),
                "samples": len(series),
            }
    return {
        "success": True,
        "title": lines[0][len("Title:") :].strip(),
        "variables": var_names,
        "samples": count,
        "summary": summary,
    }


def parse_ltspice_log(path: Path) -> Dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    meas: Dict[str, str] = {}
    skipped = ("circuit", "date", "time", "command", "error", "warning", "fatal")
    for match in re.finditer(r"^\s*(\S+):\s+(.+)$", text, re.MULTILINE):
        if match.group(1).lower() not in skipped:
            meas[match.group(1)] = match.group(2).strip()
    errors = [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip().lower().startswith(("error", "fatal")) or "error on line" in ln.lower()
    ]
    return {
        "success": True,
        "measurements": meas,
        "errors": errors[:20],
        "has_measurement": bool(meas),
    }


# ---------------------------------------------------------------------------
# ERC / DRC diagnosis: KiCad JSON report -> cause + fix hint
#
# KiCad's violation ``type`` vocabulary has changed between versions, so the
# mapping below matches on substrings of type+description and falls back to a
# generic entry.  Unmatched types are listed in ``coverage.unmapped_types``
# instead of being silently guessed at.
# ---------------------------------------------------------------------------

GROUND_NET_NAMES = {"GND", "DGND", "AGND", "GNDA", "GNDD", "PGND", "EGND"}


def _diagnose_erc(vtype: str, description: str) -> Tuple[str, str]:
    hay = f"{vtype} {description}".lower()
    if "power" in hay and ("not_connected" in hay or "not_driven" in hay or "undriven" in hay):
        return (
            "A power pin (VCC/VDD/...) is not connected to a driven power net.",
            "Connect the pin to a power net with a power symbol / global label, or mark it "
            "no-connect only if the datasheet says the pin may float.",
        )
    if "power" in hay and "multiple" in hay:
        return (
            "A power pin is connected to more than one power source / conflicting power nets.",
            "Check for duplicate power symbols driving the same net, or a power net tied to two rails.",
        )
    if "global" in hay and "multiple" in hay:
        return (
            "The same global label appears more than once with conflicting meaning, or a global "
            "label is defined inconsistently across sheets.",
            "Make global labels unique per net, or use hierarchical labels if the net is sheet-local.",
        )
    if "dangling" in hay:
        return (
            "A wire or label ends in mid-air without reaching a pin or junction.",
            "Extend the wire to a pin, or delete the dangling stub.",
        )
    if "pin_to_pin" in hay or "pin to pin" in hay:
        return (
            "Two pins are joined directly, which KiCad flags for inspection (often a short or a "
            "pin joined to the wrong neighbour).",
            "Confirm the two pins belong on the same net; if not, re-route the wire.",
        )
    if "multiple_drivers" in hay or "multiple drivers" in hay:
        return (
            "More than one output driver drives the same net.",
            "Check for two outputs tied together, or a bidirectional pin set as output on both ends.",
        )
    if "input_output" in hay or "conflict" in hay:
        return (
            "An input and an output are connected in a way KiCad considers conflicting.",
            "Check pin types: a pin drawn as input/output may need its type corrected, or the net split.",
        )
    if "no_connect" in hay or "unconnected" in hay or "not_connected" in hay:
        return (
            "A pin is left unconnected and has not been marked no-connect.",
            "Connect it, or add a no-connect marker if the datasheet permits floating it. "
            "Do not no-connect power pins unless the datasheet explicitly allows it.",
        )
    if "footprint" in hay:
        return (
            "The assigned footprint does not match the symbol's footprint filters.",
            "Re-check the footprint against the symbol's filter and the datasheet package.",
        )
    if "label" in hay:
        return (
            "A label problem (duplicate, dangling, or name mismatch) on a net.",
            "Check label spelling and that each label ends on a wire.",
        )
    return (
        "KiCad flagged this item; see the raw description and location.",
        "Inspect the item at the reported location and fix the underlying connection.",
    )


def explain_erc_report(data: Dict[str, Any], limit: int = 50) -> Dict[str, Any]:
    """Diagnose a parsed ``kicad-cli sch erc --format json`` report."""
    raw: List[Dict[str, Any]] = list(data.get("violations", []) or [])
    for sheet in data.get("sheets", []) or []:
        raw.extend(sheet.get("violations", []) or [])
    issues, counts, unmapped = [], {"error": 0, "warning": 0, "info": 0}, set()
    for v in raw:
        severity = str(v.get("severity", "error")).lower()
        if severity in counts:
            counts[severity] += 1
        vtype, description = str(v.get("type", "unknown")), str(v.get("description", ""))
        cause, fix = _diagnose_erc(vtype, description)
        if cause.startswith("KiCad flagged"):
            unmapped.add(vtype)
        locations = [
            {"description": it.get("description", ""), "pos": it.get("pos")}
            for it in v.get("items", []) or []
        ]
        if len(issues) < limit:
            issues.append(
                {
                    "severity": severity,
                    "type": vtype,
                    "description": description,
                    "cause": cause,
                    "fix": fix,
                    "locations": locations,
                }
            )
    return {
        "success": True,
        "source": data.get("source"),
        "counts": counts,
        "total_violations": len(raw),
        "issues": issues,
        "coverage": {
            "unmapped_types": sorted(unmapped),
            "note": "Diagnosis is a heuristic map over violation type/description; "
            "the raw description is always preserved. Unmapped types fall back to a generic hint.",
        },
    }


def _diagnose_drc(vtype: str, description: str) -> Tuple[str, str]:
    hay = f"{vtype} {description}".lower()
    if "silk" in hay and "clipped" in hay:
        return (
            "Silkscreen extends beyond the board edge or off the solder mask.",
            "Move or shrink the silkscreen text/graphic so it stays on the board and clear of pads.",
        )
    if "silk" in hay:
        return (
            "Silkscreen overlaps or is too close to another silkscreen item or a pad.",
            "Space silkscreen text away from pads and neighbouring markings (DRC silk clearance).",
        )
    if "non-mirrored" in hay or "non_mirrored" in hay:
        return (
            "Text on a back-side footprint is not mirrored, so it reads backwards from the back.",
            "Enable 'mirror text on back' for the footprint, or move the text to the Fab layer.",
        )
    if "short" in hay:
        return (
            "Copper of two different nets touches or overlaps (a short).",
            "Separate the nets with clearance, or fix the net assignment on the offending pads/tracks.",
        )
    if "unconnected" in hay:
        return (
            "A net has pads that are not routed together.",
            "Route the net, or remove the stray pad/net if it is not intended.",
        )
    if "courtyard" in hay:
        return (
            "Footprint courtyards overlap or a footprint has no courtyard.",
            "Move the footprints apart, or add a courtyard to the footprint library entry.",
        )
    if "drill" in hay or "hole" in hay:
        return (
            "A drill/hole violates a size or clearance rule.",
            "Check drill diameter and hole-to-copper/hole-to-hole clearances for the affected pads.",
        )
    if "track_width" in hay or "track width" in hay:
        return (
            "A track is narrower than its net class minimum.",
            "Widen the track or correct the net class assignment.",
        )
    if "clearance" in hay:
        return (
            "Copper is closer than the clearance rule allows.",
            "Increase spacing between the two items, or correct a net class / zone setting.",
        )
    if "via" in hay:
        return (
            "A via violates a size, annular-ring, or placement rule.",
            "Check via diameter/annular ring and that the via is on the intended layer pair.",
        )
    if "zone" in hay:
        return (
            "A copper zone has a fill, clearance, or connectivity problem.",
            "Refill the zone after placement changes and check zone clearance / thermal relief settings.",
        )
    if "length" in hay or "impedance" in hay:
        return (
            "A track length or impedance constraint is not met.",
            "Adjust routing to meet the length/impedance target for that net class.",
        )
    return (
        "KiCad flagged this item; see the raw description and location.",
        "Inspect the item at the reported location against the design rules.",
    )


def explain_drc_report(data: Dict[str, Any], limit: int = 50) -> Dict[str, Any]:
    """Diagnose a parsed ``kicad-cli pcb drc --format json`` report."""
    raw = data.get("violations", []) or []
    issues, counts, unmapped = [], {"error": 0, "warning": 0, "info": 0, "exclusion": 0}, set()
    for v in raw:
        severity = str(v.get("severity", "error")).lower()
        if severity in counts:
            counts[severity] += 1
        vtype, description = str(v.get("type", "unknown")), str(v.get("description", ""))
        cause, fix = _diagnose_drc(vtype, description)
        if cause.startswith("KiCad flagged"):
            unmapped.add(vtype)
        locations = [
            {"description": it.get("description", ""), "pos": it.get("pos")}
            for it in v.get("items", []) or []
        ]
        if len(issues) < limit:
            issues.append(
                {
                    "severity": severity,
                    "type": vtype,
                    "description": description,
                    "cause": cause,
                    "fix": fix,
                    "locations": locations,
                }
            )
    unconnected = data.get("unconnected_items", []) or []
    return {
        "success": True,
        "source": data.get("source"),
        "counts": counts,
        "total_violations": len(raw),
        "unconnected_items": unconnected[:limit],
        "issues": issues,
        "coverage": {
            "unmapped_types": sorted(unmapped),
            "note": "Diagnosis is a heuristic map over violation type/description; "
            "the raw description is always preserved.",
        },
    }


# ---------------------------------------------------------------------------
# Board audits: decoupling, testpoints, silkscreen, copper by class, unrouted
# ---------------------------------------------------------------------------


def _is_capacitor(fp: Dict[str, Any]) -> bool:
    return bool(CAP_VALUE_RE.match(fp["value"].strip()))


def _pad_nets(fp: Dict[str, Any]) -> set:
    return {p["net"] for p in fp["pads"] if p["net"]}


def audit_decoupling(board_path: Path, max_distance_mm: float = 5.0) -> Dict[str, Any]:
    """Every non-capacitor footprint on a power net should have a capacitor
    on the same net + ground within ``max_distance_mm`` (board file only)."""
    fps = board_footprints(parse_sexp(board_path))
    caps = [fp for fp in fps if _is_capacitor(fp) and fp["at"]]
    issues: List[Dict[str, Any]] = []
    checked = 0
    for fp in fps:
        if not fp["at"] or _is_capacitor(fp):
            continue
        if any(
            token in fp["lib_id"].lower()
            for token in ("testpoint", "fiducial", "mountinghole", "mounting_hole")
        ):
            continue
        power = {
            n for n in _pad_nets(fp) if POWER_NET_RE.match(n) and n.upper() not in GROUND_NET_NAMES
        }
        for net in sorted(power):
            checked += 1
            nearest = None
            for cap in caps:
                if cap is fp:
                    continue
                nets = _pad_nets(cap)
                if net in nets and nets & GROUND_NET_NAMES:
                    dist = math.hypot(fp["at"][0] - cap["at"][0], fp["at"][1] - cap["at"][1])
                    nearest = dist if nearest is None else min(nearest, dist)
            if nearest is None:
                issues.append(
                    {
                        "kind": "missing_decoupling",
                        "reference": fp["reference"],
                        "net": net,
                        "detail": f"No capacitor on {net}+GND near {fp['reference']}.",
                    }
                )
            elif nearest > max_distance_mm:
                issues.append(
                    {
                        "kind": "decoupling_too_far",
                        "reference": fp["reference"],
                        "net": net,
                        "distance_mm": round(nearest, 2),
                        "detail": f"Nearest {net}+GND capacitor is {nearest:.1f} mm from "
                        f"{fp['reference']} (target <= {max_distance_mm} mm).",
                    }
                )
    return {
        "success": True,
        "verdict": "ok" if not issues else "issues",
        "issues": issues,
        "power_nets_checked": checked,
        "coverage": {
            "footprints": len(fps),
            "capacitors": len(caps),
            "max_distance_mm": max_distance_mm,
            "note": "Board-file only: capacitors not yet placed/synced are invisible, "
            "and a capacitor on the net is not proof of a short ground loop.",
        },
    }


def audit_testpoints(board_path: Path) -> Dict[str, Any]:
    """Testpoint coverage: every power net and GND should have a testpoint."""
    fps = board_footprints(parse_sexp(board_path))
    tps = [fp for fp in fps if "testpoint" in fp["lib_id"].lower()]
    covered = sorted({p["net"] for fp in tps for p in fp["pads"] if p["net"]})
    board_nets = {p["net"] for fp in fps for p in fp["pads"] if p["net"]}
    power_nets = sorted(
        n for n in board_nets if POWER_NET_RE.match(n) and n.upper() not in GROUND_NET_NAMES
    )
    issues: List[Dict[str, Any]] = []
    if not tps:
        issues.append(
            {
                "kind": "no_testpoints",
                "severity": "warning",
                "detail": "No TestPoint footprints on the board.",
            }
        )
    for net in power_nets:
        if net not in covered:
            issues.append(
                {"kind": "power_net_without_testpoint", "severity": "warning", "net": net}
            )
    if board_nets & GROUND_NET_NAMES and not (set(covered) & GROUND_NET_NAMES):
        issues.append({"kind": "ground_without_testpoint", "severity": "warning", "net": "GND"})
    return {
        "success": True,
        "verdict": "ok" if not issues else "issues",
        "testpoint_count": len(tps),
        "testpoints": [fp["reference"] for fp in tps],
        "nets_covered": covered,
        "issues": issues,
        "coverage": {
            "footprints": len(fps),
            "note": "Detection is by footprint lib_id containing 'testpoint'; "
            "pads labelled TP in another footprint family are not counted.",
        },
    }


def audit_silkscreen(board_path: Path, clearance_mm: float = 0.25) -> Dict[str, Any]:
    """Silkscreen text anchors that fall on (or within clearance of) a pad."""
    board = parse_sexp(board_path)
    fps = board_footprints(board)
    texts = board_silk_texts(board)
    issues: List[Dict[str, Any]] = []
    for text in texts:
        for fp in fps:
            if not fp["at"]:
                continue
            for pad in fp["pads"]:
                if not pad["at"] or not pad["size"]:
                    continue
                if not {f"{text['layer'][0]}.Cu", "*.Cu"} & set(pad["layers"]):
                    continue
                cx, cy = _on_board(fp["at"], pad["at"])
                turn = [0.0, 0.0, -pad["angle"]]
                dx, dy = _on_board(turn, [text["at"][0] - cx, text["at"][1] - cy])
                hw = pad["size"][0] / 2 + clearance_mm
                hh = pad["size"][1] / 2 + clearance_mm
                if abs(dx) <= hw and abs(dy) <= hh:
                    issues.append(
                        {
                            "kind": "silk_text_on_pad",
                            "reference": text["reference"],
                            "text": text["text"],
                            "layer": text["layer"],
                            "pad_reference": fp["reference"],
                            "pad": pad["number"],
                            "detail": f"Silkscreen '{text['text']}' of {text['reference']} sits "
                            f"on pad {pad['number']} of {fp['reference']} "
                            f"(clearance {clearance_mm} mm).",
                        }
                    )
                    break
    return {
        "success": True,
        "verdict": "ok" if not issues else "issues",
        "issues": issues,
        "coverage": {
            "silk_texts_checked": len(texts),
            "clearance_mm": clearance_mm,
            "note": "Tests the anchor point of each visible text, not its extent; DRC "
            "silkscreen clearance remains the authoritative check.",
        },
    }


def _classify_net(net: str) -> str:
    upper = net.upper()
    if upper in GROUND_NET_NAMES or upper.endswith("_GND"):
        return "ground"
    if POWER_NET_RE.match(net):
        return "power"
    if net.endswith(("_P", "_N", "_+", "_-")):
        return "differential"
    if "CLK" in upper or "OSC" in upper or upper in ("SCL", "SDA"):
        return "clock"
    return "signal"


def summarize_copper_by_class(board_path: Path) -> Dict[str, Any]:
    """Routed copper grouped by net class (name heuristic, not net classes)."""
    tracks = board_tracks(parse_sexp(board_path))
    by_class: Dict[str, Dict[str, Any]] = {}
    for t in tracks:
        entry = by_class.setdefault(
            _classify_net(t["net"]),
            {"nets": set(), "segments": 0, "length_mm": 0.0, "widths": [], "layers": set()},
        )
        entry["nets"].add(t["net"])
        entry["segments"] += 1
        entry["length_mm"] += math.hypot(t["end"][0] - t["start"][0], t["end"][1] - t["start"][1])
        if t["width"]:
            entry["widths"].append(t["width"])
        entry["layers"].add(t["layer"])
    classes = {}
    for name, entry in sorted(by_class.items()):
        classes[name] = {
            "net_count": len(entry["nets"]),
            "nets": sorted(entry["nets"]),
            "segments": entry["segments"],
            "length_mm": round(entry["length_mm"], 3),
            "avg_width_mm": (
                round(sum(entry["widths"]) / len(entry["widths"]), 4) if entry["widths"] else None
            ),
            "layers": sorted(entry["layers"]),
        }
    return {
        "success": True,
        "classes": classes,
        "total_segments": len(tracks),
        "coverage": {
            "note": "Net classes are inferred from net names (power/ground/differential/"
            "clock/signal), not from the project's netclass definitions. "
            "Vias and zone fills are not included."
        },
    }


def audit_unrouted(board_path: Path, min_pads: int = 2) -> Dict[str, Any]:
    """Nets on >= min_pads pads with no routed segment and no zone pour."""
    board = parse_sexp(board_path)
    fps = board_footprints(board)
    routed = {t["net"] for t in board_tracks(board) if t["net"]}
    zoned = {z["net"] for z in board_zones(board) if z["net"]}
    pad_counts: Dict[str, int] = {}
    for fp in fps:
        for pad in fp["pads"]:
            if pad["net"]:
                pad_counts[pad["net"]] = pad_counts.get(pad["net"], 0) + 1
    issues = [
        {"kind": "unrouted_net", "net": net, "pad_count": count}
        for net, count in sorted(pad_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count >= min_pads and net not in routed and net not in zoned
    ]
    return {
        "success": True,
        "verdict": "ok" if not issues else "issues",
        "issues": issues,
        "nets_checked": len(pad_counts),
        "coverage": {
            "min_pads": min_pads,
            "routed_nets": len(routed),
            "zoned_nets": sorted(zoned),
            "note": "Segment-based: a net poured only by a zone is excluded via the "
            "zone list. Single-pad nets (test points, NC) are below min_pads.",
        },
    }


# ---------------------------------------------------------------------------
# Pattern instantiation plans (batch_add_and_connect-shaped, read-only)
# ---------------------------------------------------------------------------


def plan_pattern_instantiation(
    name: str,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    spacing_mm: float = 10.0,
    power_net: str = "+3V3",
    ground_net: str = "GND",
) -> Dict[str, Any]:
    """Turn a pattern into concrete ``batch_add_and_connect`` components.

    Read-only: returns the plan; the caller applies it with
    ``batch_add_and_connect``. Net tokens ``power``/``ground`` map to the
    given rails; every other token is used verbatim as a net name, so the
    caller must confirm the names match the sheet before applying.
    """
    if name not in PATTERNS:
        return {
            "success": False,
            "message": f"Unknown pattern {name!r}. Available: {sorted(PATTERNS)}",
        }
    pattern = PATTERNS[name]
    wiring_by_role: Dict[str, Dict[str, str]] = {}
    for entry in pattern.get("wiring", []):
        wiring_by_role.setdefault(entry["role"], {})[entry["pin"]] = entry["net"]
    components = []
    for index, comp in enumerate(pattern["components"]):
        nets = {}
        for pin, token in wiring_by_role.get(comp.get("role", ""), {}).items():
            nets[pin] = (
                power_net if token == "power" else ground_net if token == "ground" else token
            )
        components.append(
            {
                "symbol": comp["lib_id"],
                "reference": comp["reference"],
                "value": comp["value"],
                "footprint": comp.get("footprint"),
                "position": {"x": round(origin_x + index * spacing_mm, 3), "y": round(origin_y, 3)},
                "nets": nets,
            }
        )
    return {
        "success": True,
        "pattern": name,
        "components": components,
        "unmapped_wiring": [
            e
            for e in pattern.get("wiring", [])
            if e["role"] not in {c.get("role") for c in pattern["components"]}
        ],
        "how_to_apply": "Call batch_add_and_connect with schematicPath and these components. "
        "Power/ground nets are wired as plain labels; add power symbols or switch "
        "labelType to 'global_label' for cross-sheet rails. Verify every lib_id "
        "with search_symbols first — this plan does not write anything.",
        "coverage": {
            "power_net": power_net,
            "ground_net": ground_net,
            "note": "Reference designators use '?' so KiCad assigns the next free number.",
        },
    }


def apply_pattern_params(plan: Dict[str, Any], schematic_path: str) -> Dict[str, Any]:
    """Convert a ``plan_pattern_instantiation`` result into batch_add_and_connect params."""
    return {
        "schematicPath": schematic_path,
        "components": plan["components"],
    }


# ---------------------------------------------------------------------------
# Project profile (delegation defaults, stored as a sidecar JSON)
# ---------------------------------------------------------------------------

PROFILE_DEFAULTS: Dict[str, Any] = {
    "powerNet": "+3V3",
    "groundNet": "GND",
    "placementPassScore": 80,
    "decouplingMaxMm": 5.0,
}


def profile_path(project_dir: Path) -> Path:
    return Path(project_dir) / ".kicad-mcp" / "profile.json"


def load_project_profile(project_dir: Path) -> Dict[str, Any]:
    """Load ``.kicad-mcp/profile.json`` over defaults; never raises on bad files.

    A malformed profile degrades to defaults with ``profile_error`` set, so an
    agent can still work and report the problem instead of failing hard.
    """
    profile: Dict[str, Any] = dict(PROFILE_DEFAULTS)
    path = profile_path(project_dir)
    if not path.is_file():
        return {**profile, "source": None, "profile_error": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        return {**profile, "source": str(path), "profile_error": str(exc)}
    if not isinstance(raw, dict):
        return {**profile, "source": str(path), "profile_error": "profile is not a JSON object"}
    for key in PROFILE_DEFAULTS:
        if key in raw:
            profile[key] = raw[key]
    return {**profile, "source": str(path), "profile_error": None}


def validate_profile_update(update: Dict[str, Any]) -> Optional[str]:
    """Return an error string if ``update`` has bad types, else None."""
    if not isinstance(update, dict):
        return "update must be a JSON object"
    for key, value in update.items():
        if key in ("powerNet", "groundNet"):
            if not isinstance(value, str) or not value:
                return f"{key} must be a non-empty string"
        elif key == "placementPassScore":
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not 0 <= value <= 100
            ):
                return "placementPassScore must be a number between 0 and 100"
        elif key == "decouplingMaxMm":
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                return "decouplingMaxMm must be a positive number"
    return None


# ---------------------------------------------------------------------------
# Preflight (pure: collected checks -> verdict)
# ---------------------------------------------------------------------------


def summarize_preflight(checks: Dict[str, Any]) -> Dict[str, Any]:
    """Combine named checks into a delegation readiness verdict.

    ``ok`` = every check passed; ``degraded`` = only optional checks failed
    (work is possible, some tools unavailable); ``blocked`` = a required
    check failed (mutations must not be attempted).
    """
    blocking: List[str] = []
    degraded: List[str] = []
    for name, check in checks.items():
        if check.get("ok"):
            continue
        if check.get("required", True):
            blocking.append(name)
        else:
            degraded.append(name)
    verdict = "blocked" if blocking else ("degraded" if degraded else "ok")
    return {
        "success": True,
        "verdict": verdict,
        "checks": checks,
        "blocking": blocking,
        "degraded": degraded,
    }


def find_lock_files(project_dir: Path) -> List[str]:
    """KiCad lock files (``*.lck``) in a project dir — heuristic open-project signal."""
    if not project_dir.is_dir():
        return []
    return sorted(str(p) for p in project_dir.glob("*.lck"))


# ---------------------------------------------------------------------------
# Design context (pure summaries for one-call orientation)
# ---------------------------------------------------------------------------


def summarize_board_context(board_path: Path) -> Dict[str, Any]:
    board = parse_sexp(board_path)
    fps = board_footprints(board)
    outline = board_outline(board)
    return {
        "path": str(board_path),
        "footprint_count": len(fps),
        "references": sorted(fp["reference"] for fp in fps if fp.get("reference")),
        "outline_found": outline.get("found", False),
        "outline_bbox": outline.get("bbox"),
        "zone_count": board_zone_count(board),
        "track_count": len(board_tracks(board)),
    }


def summarize_schematic_context(schematic_path: Path) -> Dict[str, Any]:
    sch = parse_sexp(schematic_path)
    comps = schematic_components(sch)
    by_value: Dict[str, int] = {}
    for comp in comps:
        by_value[comp.get("value") or "(no value)"] = (
            by_value.get(comp.get("value") or "(no value)", 0) + 1
        )
    return {
        "path": str(schematic_path),
        "component_count": len(comps),
        "references": sorted(c["reference"] for c in comps if c.get("reference")),
        "components_by_value": dict(sorted(by_value.items(), key=lambda kv: -kv[1])[:10]),
        "label_count": len(schematic_labels(sch)),
    }


# ---------------------------------------------------------------------------
# Composite review verdict (pure: section summaries -> verdict + issues)
# ---------------------------------------------------------------------------


def summarize_review(sections: Dict[str, Any], mode: str = "review") -> Dict[str, Any]:
    """Combine per-section summaries into a PASS/REVIEW/FAIL/INCOMPLETE verdict.

    Each section summary is a small dict the handler built; the rules here are
    deliberately conservative: any incomplete requested check forces
    INCOMPLETE (never PASS on partial evidence), and a definite error
    forces FAIL even when other checks are incomplete.
    """
    issues: List[Dict[str, Any]] = []
    incomplete: List[str] = []

    def flag(section: str, severity: str, kind: str, detail: str) -> None:
        issues.append({"section": section, "severity": severity, "kind": kind, "detail": detail})

    def section(name: str) -> Dict[str, Any]:
        data = sections.get(name) or {}
        if not data.get("ran"):
            incomplete.append(name)
        return data

    erc = section("erc") if "erc" in sections else {}
    if erc.get("ran"):
        if erc.get("errors", 0):
            flag("erc", "error", "erc_errors", f"{erc['errors']} ERC error(s)")
        if erc.get("warnings", 0):
            flag("erc", "warning", "erc_warnings", f"{erc['warnings']} ERC warning(s)")

    drc = section("drc") if "drc" in sections else {}
    if drc.get("ran"):
        if drc.get("errors", 0):
            flag("drc", "error", "drc_errors", f"{drc['errors']} DRC error(s)")
        if drc.get("warnings", 0):
            flag("drc", "warning", "drc_warnings", f"{drc['warnings']} DRC warning(s)")

    sync = section("sync") if "sync" in sections else {}
    if sync.get("ran"):
        if sync.get("footprint_mismatches") or sync.get("unplaced_on_board"):
            flag(
                "sync",
                "error",
                "sync_mismatch",
                f"{len(sync.get('footprint_mismatches', []))} footprint mismatch(es), "
                f"{len(sync.get('unplaced_on_board', []))} unplaced",
            )
        if sync.get("only_in_schematic") or sync.get("only_on_board"):
            flag(
                "sync",
                "warning",
                "sync_asymmetry",
                f"{len(sync.get('only_in_schematic', []))} schematic-only, "
                f"{len(sync.get('only_on_board', []))} board-only references",
            )

    pin_map = section("pin_map") if "pin_map" in sections else {}
    if pin_map.get("ran"):
        if pin_map.get("mismatches") or pin_map.get("unconnected_pads"):
            flag(
                "pin_map",
                "error",
                "pin_map_mismatch",
                f"{len(pin_map.get('mismatches', []))} pad mismatch(es), "
                f"{len(pin_map.get('unconnected_pads', []))} unconnected pad(s)",
            )

    placement = section("placement") if "placement" in sections else {}
    if placement.get("ran") and placement.get("score") is not None:
        threshold = 80
        if placement["score"] < threshold:
            flag(
                "placement",
                "error" if mode == "fab" else "warning",
                "placement_score",
                f"Placement score {placement['score']}/100 (fab gate: >= {threshold})",
            )

    decoupling = section("decoupling") if "decoupling" in sections else {}
    if decoupling.get("ran"):
        missing = decoupling.get("missing", 0)
        if missing:
            flag(
                "decoupling",
                "error",
                "missing_decoupling",
                f"{missing} power net(s) without a nearby capacitor",
            )
        if decoupling.get("too_far", 0):
            flag(
                "decoupling",
                "warning",
                "decoupling_too_far",
                f"{decoupling['too_far']} capacitor(s) too far from their power pin",
            )

    for name in ("testpoints", "silkscreen"):
        data = section(name) if name in sections else {}
        if data.get("ran") and data.get("issue_count"):
            flag(name, "warning", f"{name}_issues", f"{data['issue_count']} issue(s)")

    unrouted = section("unrouted") if "unrouted" in sections else {}
    if unrouted.get("ran") and unrouted.get("issue_count"):
        flag(
            "unrouted",
            "error",
            "unrouted_nets",
            f"{unrouted['issue_count']} net(s) with >= 2 pads and no copper",
        )

    manufacturing = section("manufacturing") if "manufacturing" in sections else {}
    if manufacturing.get("ran"):
        verdict = manufacturing.get("verdict")
        if verdict == "NOT READY":
            flag(
                "manufacturing",
                "error",
                "manufacturing_not_ready",
                "validate_for_manufacturing: NOT READY",
            )
        elif verdict in ("READY_WITH_WARNINGS", "INCOMPLETE"):
            flag(
                "manufacturing",
                "warning",
                "manufacturing_warnings",
                f"validate_for_manufacturing: {verdict}",
            )

    bom = section("bom") if "bom" in sections else {}
    if bom.get("ran"):
        if bom.get("out_of_stock", 0):
            flag("bom", "error", "bom_out_of_stock", f"{bom['out_of_stock']} out-of-stock line(s)")
        if bom.get("issue_count"):
            flag("bom", "warning", "bom_issues", f"{bom['issue_count']} BOM issue(s)")

    if any(i["severity"] == "error" for i in issues):
        verdict = "FAIL"
    elif incomplete:
        verdict = "INCOMPLETE"
    elif issues:
        verdict = "REVIEW"
    else:
        verdict = "PASS"
    return {
        "success": True,
        "verdict": verdict,
        "mode": mode,
        "issues": issues,
        "incomplete_checks": incomplete,
        "coverage": {
            "checks_requested": sorted(sections),
            "note": "INCOMPLETE means a requested check could not run; it is never reported as PASS.",
        },
    }
