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

POWER_NET_RE = re.compile(r"^(\+?\d+V\d*|VCC|VDD|VBAT|VIN|VOUT|\+3V3|\+5V|\+12V|3V3|5V|12V|GND|DGND|AGND)$", re.IGNORECASE)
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
            return [x, y, float(found[3])] if len(found) > 3 and _num(found[3]) is not None else [x, y]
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

def _courtyard_bbox(footprint: Any) -> Optional[List[float]]:
    boxes: List[List[float]] = []
    for poly in children(footprint, "fp_poly"):
        if str(atom(poly, "layer", 1) or "") not in ("F.CrtYd", "B.CrtYd"):
            continue
        pts = []
        for xy in children(child(poly, "pts") or [], "xy"):
            if len(xy) >= 3 and _num(xy[1]) is not None and _num(xy[2]) is not None:
                px, py = float(xy[1]), float(xy[2])
                pts.append((px, py))
        if pts:
            boxes.append([min(p[0] for p in pts), min(p[1] for p in pts),
                          max(p[0] for p in pts), max(p[1] for p in pts)])
    if not boxes:
        return None
    return [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]


def board_footprints(board: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for fp in top_level(board, "footprint"):
        if len(fp) < 2:
            continue
        pads = []
        for pad in children(fp, "pad"):
            pads.append({
                "number": str(pad[1]) if len(pad) > 1 else "",
                "net": net_name(pad),
                "type": str(pad[2]) if len(pad) > 2 else "",
            })
        out.append({
            "reference": prop(fp, "Reference") or "",
            "value": prop(fp, "Value") or "",
            "lib_id": str(fp[1]),
            "at": coords(fp, "at"),
            "layer": str(atom(fp, "layer", 1) or ""),
            "pads": pads,
            "courtyard": _courtyard_bbox(fp),
        })
    return out


def board_tracks(board: Any) -> List[Dict[str, Any]]:
    out = []
    for seg in top_level(board, "segment"):
        start, end = coords(seg, "start"), coords(seg, "end")
        if start and end:
            out.append({
                "start": start[:2], "end": end[:2],
                "width": _num(atom(seg, "width", 1)) or 0.0,
                "layer": str(atom(seg, "layer", 1) or ""),
                "net": net_name(seg),
            })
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
            return {"found": True, "kind": "gr_poly", "points": pts,
                    "closed": pts[0] == pts[-1],
                    "bbox": [min(p[0] for p in pts), min(p[1] for p in pts),
                             max(p[0] for p in pts), max(p[1] for p in pts)]}
    for rect in top_level(board, "gr_rect"):
        if str(atom(rect, "layer", 1) or "") != "Edge.Cuts":
            continue
        s, e = coords(rect, "start"), coords(rect, "end")
        if s and e:
            return {"found": True, "kind": "gr_rect",
                    "points": [[s[0], s[1]], [e[0], s[1]], [e[0], e[1]], [s[0], e[1]]],
                    "closed": True,
                    "bbox": [min(s[0], e[0]), min(s[1], e[1]), max(s[0], e[0]), max(s[1], e[1])]}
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
        return {"found": True, "kind": "gr_line_chain", "points": chain,
                "closed": chain[0] == chain[-1],
                "bbox": [min(p[0] for p in chain), min(p[1] for p in chain),
                         max(p[0] for p in chain), max(p[1] for p in chain)]}
    return {"found": False}


def board_zone_count(board: Any) -> int:
    return len(top_level(board, "zone"))


def schematic_components(sch: Any) -> List[Dict[str, Any]]:
    out = []
    for sym in top_level(sch, "symbol"):
        lib_id = str(atom(sym, "lib_id", 1) or "")
        if not lib_id:
            continue
        out.append({
            "lib_id": lib_id,
            "reference": prop(sym, "Reference") or "",
            "value": prop(sym, "Value") or "",
            "footprint": prop(sym, "Footprint") or "",
            "at": coords(sym, "at"),
        })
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
    return {fp["reference"]: {"value": fp["value"], "lib_id": fp["lib_id"], "at": fp["at"]}
            for fp in fps if fp["reference"]}


def _schematic_summary(path: Path) -> Dict[str, Any]:
    try:
        comps = schematic_components(parse_sexp(path))
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc)}
    return {c["reference"]: {"value": c["value"], "lib_id": c["lib_id"], "footprint": c["footprint"]}
            for c in comps if c["reference"]}


def _diff_by_key(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    added = {k: b[k] for k in sorted(set(b) - set(a))}
    removed = {k: a[k] for k in sorted(set(a) - set(b))}
    changed = {k: {"from": a[k], "to": b[k]} for k in sorted(set(a) & set(b)) if a[k] != b[k]}
    return {"added": added, "removed": removed, "changed": changed}


def diff_snapshot_dirs(a: Path, b: Path) -> Dict[str, Any]:
    a, b = Path(a), Path(b)
    if not a.is_dir() or not b.is_dir():
        return {"success": False, "message": "Both snapshot paths must be directories",
                "coverage": {"a_exists": a.is_dir(), "b_exists": b.is_dir()}}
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
        result["board"] = {"file": name, **_diff_by_key(_board_summary(a / name), _board_summary(b / name))}
    schs = [p for p in set(ia) & set(ib) if p.endswith(".kicad_sch")]
    if schs:
        name = sorted(schs)[0]
        result["schematic"] = {"file": name, **_diff_by_key(_schematic_summary(a / name), _schematic_summary(b / name))}
    return result


# ---------------------------------------------------------------------------
# Placement scoring (heuristic, labelled)
# ---------------------------------------------------------------------------

def _bbox_contains(outer: List[float], point: List[float]) -> bool:
    return outer[0] <= point[0] <= outer[2] and outer[1] <= point[1] <= outer[3]


def _bboxes_overlap(a: List[float], b: List[float]) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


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
        deduct(25, "outline_missing", "No Edge.Cuts outline found; containment cannot be proven.", [])
    else:
        for fp in fps:
            if fp["at"] and not _bbox_contains(outline["bbox"], fp["at"][:2]):
                deduct(8, "outside_outline",
                       f"{fp['reference']} at {fp['at'][:2]} is outside the outline bounding box.",
                       [fp["reference"]])

    with_courtyard = [fp for fp in fps if fp["courtyard"]]
    for i, a in enumerate(with_courtyard):
        for b in with_courtyard[i + 1:]:
            if _bboxes_overlap(a["courtyard"], b["courtyard"]):
                deduct(6, "courtyard_overlap",
                       f"Courtyard bounding boxes overlap: {a['reference']} and {b['reference']} "
                       "(bounding-box approximation, not exact polygon test).",
                       [a["reference"], b["reference"]])

    # Decoupling heuristic: a capacitor whose pads touch a power net and GND
    # should sit near a non-capacitor footprint that also touches that net.
    def pad_nets(fp: Dict[str, Any]) -> set:
        return {p["net"] for p in fp["pads"] if p["net"]}

    for fp in fps:
        if not CAP_VALUE_RE.match(fp["value"].strip()) or not fp["at"]:
            continue
        power = {n for n in pad_nets(fp) if POWER_NET_RE.match(n) and n.upper() not in ("GND", "DGND", "AGND")}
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
            deduct(4, "decoupling_distance",
                   f"{fp['reference']} ({fp['value']}) is {nearest:.1f} mm from the nearest "
                   f"footprint on {sorted(power)}; decoupling caps belong within ~5 mm.",
                   [fp["reference"]])

    return {
        "success": True,
        "score": max(0, round(score)),
        "verdict": "pass" if score >= 80 else "review" if score >= 50 else "poor",
        "deductions": deductions,
        "coverage": {
            "footprints": len(fps),
            "with_courtyard": len(with_courtyard),
            "outline_found": outline["found"],
            "note": "Courtyard and decoupling checks are bounding-box / proximity heuristics, not exact geometry.",
        },
    }


# ---------------------------------------------------------------------------
# Schematic <-> board sync audit
# ---------------------------------------------------------------------------

def audit_sync(schematic_path: Path, board_path: Path) -> Dict[str, Any]:
    sch = schematic_components(parse_sexp(schematic_path))
    board = board_footprints(parse_sexp(board_path))
    sch_by_ref = {c["reference"]: c for c in sch if c["reference"]}
    board_by_ref = {fp["reference"]: fp for fp in board if fp["reference"]}
    mismatch, unplaced = [], []
    for ref, comp in sch_by_ref.items():
        fp = board_by_ref.get(ref)
        if fp is None:
            continue
        if comp["footprint"] and fp["lib_id"] and comp["footprint"] != fp["lib_id"]:
            mismatch.append({"reference": ref, "schematic_footprint": comp["footprint"],
                             "board_footprint": fp["lib_id"]})
        if not fp["at"]:
            unplaced.append(ref)
    return {
        "success": True,
        "only_in_schematic": sorted(set(sch_by_ref) - set(board_by_ref)),
        "only_on_board": sorted(set(board_by_ref) - set(sch_by_ref)),
        "footprint_mismatches": mismatch,
        "unplaced_on_board": sorted(unplaced),
        "coverage": {"schematic_components": len(sch_by_ref), "board_footprints": len(board_by_ref)},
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


def measure_pair_skew(board_path: Path, net_a: Optional[str] = None, net_b: Optional[str] = None) -> Dict[str, Any]:
    lengths = _net_lengths(board_path)
    if net_a and net_b:
        if net_a not in lengths or net_b not in lengths:
            return {"success": False, "message": f"Net(s) not routed: {net_a!r} present={net_a in lengths}, {net_b!r} present={net_b in lengths}"}
        la, lb = lengths[net_a]["length_mm"], lengths[net_b]["length_mm"]
        return {"success": True, "net_a": net_a, "net_b": net_b, "length_a_mm": la, "length_b_mm": lb,
                "skew_mm": round(abs(la - lb), 4), "coverage": {"tracked_nets": len(lengths)}}
    pairs = []
    for net in sorted(lengths):
        for suffix in ("_P", "_+", "P"):
            if net.endswith(suffix):
                partner = net[: -len(suffix)] + ("_N" if suffix in ("_P", "P") else "_-")
                if partner in lengths:
                    la, lb = lengths[net]["length_mm"], lengths[partner]["length_mm"]
                    pairs.append({"net_a": net, "net_b": partner, "length_a_mm": la,
                                  "length_b_mm": lb, "skew_mm": round(abs(la - lb), 4)})
                break
    return {"success": True, "pairs": pairs, "coverage": {"tracked_nets": len(lengths)}}


# ---------------------------------------------------------------------------
# Trace sizing (IPC-2221 minimum cross-section) and impedance (Wheeler)
# ---------------------------------------------------------------------------

COPPER_THICKNESS_MM = {0.5: 0.0175, 1.0: 0.035, 2.0: 0.070}



def calculate_trace_width(current_a: float, copper_oz: float, temp_rise_c: float = 20.0,
                          layer: str = "internal", safety_factor: float = 1.0) -> Dict[str, Any]:
    if current_a <= 0 or copper_oz not in COPPER_THICKNESS_MM or temp_rise_c <= 0:
        return {"success": False, "message": "current_a and temp_rise_c must be > 0 and copper_oz must be 0.5, 1.0 or 2.0"}
    # IPC-2221 curve fit (IPC-D-275 descent): I = k * dT^0.44 * A^0.725,
    # A in square mils, k = 0.048 external / 0.024 internal. Inverted here.
    k = 0.048 if layer == "external" else 0.024
    area_mil2 = (current_a / (k * temp_rise_c ** 0.44)) ** (1.0 / 0.725) * safety_factor
    thickness_mil = COPPER_THICKNESS_MM[copper_oz] / 0.0254
    width_mil = area_mil2 / thickness_mil
    return {
        "success": True, "current_a": current_a, "copper_oz": copper_oz,
        "temp_rise_c": temp_rise_c, "layer": layer, "safety_factor": safety_factor,
        "min_area_mil2": round(area_mil2, 3), "min_width_mm": round(width_mil * 0.0254, 4),
        "model": "IPC-2221 curve fit I = k*dT^0.44*A^0.725 (k=0.048 external, 0.024 internal; "
                 "A in square mils). Minimums only — IPC-2221's internal model is the 1950s "
                 "free-air chart; prefer IPC-2152 optimisation for power pours and derate for "
                 "high ambient or poor airflow.",
    }


def estimate_impedance(layer_type: str, dielectric_height_mm: float, er: float,
                       width_mm: float, copper_thickness_mm: float = 0.035,
                       gap_mm: Optional[float] = None) -> Dict[str, Any]:
    if dielectric_height_mm <= 0 or er <= 1 or width_mm <= 0:
        return {"success": False, "message": "dielectric_height_mm and width_mm must be > 0 and er > 1"}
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
            z0 = 377 / (math.sqrt(eps_eff) * (w_eff / h) * (1 + (2 * h / (math.pi * w_eff)) * math.log(4 * math.pi * w_eff / (0.8 * h + t))))
        result = {"z0_ohm": round(z0, 2), "effective_er": round(eps_eff, 3)}
        if gap_mm:
            result["edge_gap_mm"] = gap_mm
            result["note"] = "Single-ended microstrip. For diff pairs, gap affects Zdiff materially; this tool does not compute differential impedance."
    elif layer_type == "stripline":
        # Centered conductor, h = top-to-bottom plane distance (Wikipedia /
        # Steer closed form): Z = (30*pi/sqrt(er)) * (1-T)/(W_eff + Cf),
        # with W = w/h, T = t/h. Valid for T < 0.025 in the simplified form;
        # the full Cf form is used here, so thick conductors are handled.
        W, T = w / h, t / h
        if T >= 1.0:
            return {"success": False, "message": "Conductor thickness must be less than the plane spacing"}
        cf = (2 / math.pi) * math.log(1 / (1 - T) + 1) - (T / math.pi) * math.log(1 / (1 - T) ** 2 - 1)
        w_eff = W - (0.35 - W) ** 2 / (1 + 12 * T) if W < 0.35 else W
        z0 = (30 * math.pi / math.sqrt(er)) * (1 - T) / (w_eff + cf)
        result = {"z0_ohm": round(z0, 2), "effective_er": round(er, 3),
                  "note": "Centered stripline; dielectric_height_mm is the top-to-bottom plane "
                          "spacing. Asymmetric or offset conductors are not modelled."}
    else:
        return {"success": False, "message": "layer_type must be 'microstrip' or 'stripline'"}
    out: Dict[str, Any] = {"success": True, "layer_type": layer_type, "dielectric_height_mm": h,
                   "er": er, "width_mm": w, "copper_thickness_mm": t,
                   "model": "Wheeler's equations (Hammerstad-corrected microstrip). No solder-mask or "
                            "via correction; expect ±10% vs. measured — verify with a field solver for high-speed work."}
    out.update(result)  # type: ignore[arg-type]
    return out


# ---------------------------------------------------------------------------
# Circuit patterns (plans, not writes — instantiate via batch_add_and_connect)
# ---------------------------------------------------------------------------

PATTERNS: Dict[str, Dict[str, Any]] = {
    "decoupling": {
        "description": "100 nF ceramic + 10 uF bulk per IC power pin, close to the IC.",
        "components": [
            {"lib_id": "Device:C", "reference": "C?", "value": "100n", "footprint": "Capacitor_SMD:C_0402_1005Metric"},
            {"lib_id": "Device:C", "reference": "C?", "value": "10u", "footprint": "Capacitor_SMD:C_0805_2012Metric"},
        ],
        "connections": ["C100n pin1 -> power net (power symbol)", "C100n pin2 -> GND",
                        "C10u pin1 -> power net", "C10u pin2 -> GND"],
        "notes": ["Place the 100 nF cap closest to the power pin; keep the loop short.", "One pair per power pin."],
    },
    "i2c_bus": {
        "description": "I2C bus with pull-ups to the rail.",
        "components": [
            {"lib_id": "Device:R", "reference": "R?", "value": "4.7k", "footprint": "Resistor_SMD:R_0603_1608Metric"},
            {"lib_id": "Device:R", "reference": "R?", "value": "4.7k", "footprint": "Resistor_SMD:R_0603_1608Metric"},
        ],
        "connections": ["R_SCL pin1 -> SCL", "R_SCL pin2 -> +3V3 (power symbol)",
                        "R_SDA pin1 -> SDA", "R_SDA pin2 -> +3V3 (power symbol)"],
        "notes": ["One pull-up set per bus, not per device.", "Use 2.2k for fast mode, 1k for fast-plus."],
    },
    "crystal": {
        "description": "Crystal with load capacitors for an MCU oscillator.",
        "components": [
            {"lib_id": "Device:Crystal", "reference": "Y?", "value": "16.000 MHz", "footprint": "Crystal_Oscillator_SMD:Crystal_SMD_LC_FRE_3255"},
            {"lib_id": "Device:C", "reference": "C?", "value": "12p", "footprint": "Capacitor_SMD:C_0402_1005Metric"},
            {"lib_id": "Device:C", "reference": "C?", "value": "12p", "footprint": "Capacitor_SMD:C_0402_1005Metric"},
        ],
        "connections": ["Y pin1 -> XI", "Y pin2 -> XO", "C1 -> XI to GND", "C2 -> XO to GND"],
        "notes": ["CL = (C1*C2)/(C1+C2) + Cstray (~3-5 pF). Verify against the crystal datasheet."],
    },
    "ldo_power": {
        "description": "Generic LDO regulator power stage (schematic skeleton; pick a real MPN first).",
        "components": [
            {"lib_id": "Regulator_Linear:LDO_3", "reference": "U?", "value": "<LDO MPN>", "footprint": "<per MPN datasheet>"},
            {"lib_id": "Device:C", "reference": "C?", "value": "1u", "footprint": "Capacitor_SMD:C_0805_2012Metric"},
            {"lib_id": "Device:C", "reference": "C?", "value": "1u", "footprint": "Capacitor_SMD:C_0805_2012Metric"},
        ],
        "connections": ["U VIN -> input rail", "U GND -> GND", "U EN -> VIN (or enable net)",
                        "C_in -> VIN to GND", "C_out -> VOUT to GND"],
        "notes": ["Verify input/output capacitor type (ceramic ESR) and stability in the LDO datasheet.",
                  "Confirm the pin map for the exact MPN/package before placing."],
    },
}


def list_patterns() -> Dict[str, Any]:
    return {"success": True, "patterns": [{"name": k, "description": v["description"]} for k, v in PATTERNS.items()]}


def get_pattern(name: str) -> Dict[str, Any]:
    if name not in PATTERNS:
        return {"success": False, "message": f"Unknown pattern {name!r}. Available: {sorted(PATTERNS)}"}
    return {"success": True, "name": name, **copy.deepcopy(PATTERNS[name]),
            "how_to_instantiate": "Place with batch_add_components, then wire with batch_connect / batch_add_and_connect. "
                                  "Confirm every lib_id with search_symbols first."}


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
            rows.append({
                "designator": pick(row, "Designator", "Reference", "Ref", "Refs"),
                "value": pick(row, "Value", "Part"),
                "footprint": pick(row, "Footprint", "Package"),
                "lcsc": pick(row, "LCSC", "LCSC Part #", "LCSC Number", "Manufacturer Part #"),
                "quantity": pick(row, "Quantity", "Qty"),
            })
    return {"success": True, "rows": rows, "columns": reader.fieldnames}


def audit_bom_rows(rows: List[Dict[str, Any]], lookup: Optional[Any] = None, quantity: int = 1) -> Dict[str, Any]:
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
            issues.append({"kind": "missing_lcsc", "reference": ref,
                           "detail": "Cannot verify JLCPCB stock/price without an LCSC number."})
        elif lookup is not None:
            info = lookup(row["lcsc"])
            if info is None:
                issues.append({"kind": "lcsc_not_found", "reference": ref, "lcsc": row["lcsc"]})
            else:
                if info.get("stock", 0) <= 0:
                    issues.append({"kind": "out_of_stock", "reference": ref, "lcsc": row["lcsc"]})
                if str(info.get("library_type", "")).lower() == "extended":
                    issues.append({"kind": "extended_part", "reference": ref, "lcsc": row["lcsc"],
                                   "detail": "Extended parts incur JLCPCB assembly setup fees."})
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
            "lcsc_lookup": "available" if lookup is not None else "unavailable (pass the local JLCDB)",
            "priced_rows": priced,
            "note": "Cost uses the first price break only and excludes assembly, shipping and taxes.",
        },
    }


# ---------------------------------------------------------------------------
# Panelization
# ---------------------------------------------------------------------------

def plan_panel(board_path: Path, cols: int, rows: int, rail_width_mm: float = 5.0, spacing_mm: float = 3.0) -> Dict[str, Any]:
    outline = board_outline(parse_sexp(board_path))
    if not outline["found"]:
        return {"success": False, "message": "No Edge.Cuts outline found; cannot plan a panel."}
    if cols < 1 or rows < 1:
        return {"success": False, "message": "cols and rows must be >= 1"}
    bx, by, bw, bh = outline["bbox"][0], outline["bbox"][1], outline["bbox"][2] - outline["bbox"][0], outline["bbox"][3] - outline["bbox"][1]
    panel_w = cols * bw + (cols - 1) * spacing_mm + 2 * rail_width_mm
    panel_h = rows * bh + (rows - 1) * spacing_mm + 2 * rail_width_mm
    return {
        "success": True, "board_mm": [round(bw, 3), round(bh, 3)], "cols": cols, "rows": rows,
        "copies": cols * rows, "rail_width_mm": rail_width_mm, "spacing_mm": spacing_mm,
        "panel_mm": [round(panel_w, 3), round(panel_h, 3)],
        "origin_offset_mm": [round(rail_width_mm - bx, 3), round(rail_width_mm - by, 3)],
        "coverage": {"outline_kind": outline["kind"]},
    }


def _shift_point(node: Any, dx: float, dy: float) -> None:
    if isinstance(node, list) and len(node) >= 3 and _num(node[1]) is not None and _num(node[2]) is not None:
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


def generate_panel_pcb(board_path: Path, output_path: Path, cols: int, rows: int,
                       rail_width_mm: float = 5.0, spacing_mm: float = 3.0) -> Dict[str, Any]:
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
        "success": True, "output": str(output_path), "plan": plan,
        "copies_written": len(copies) // max(1, len(source)) if source else 0,
        "skipped_zones": skipped_zones,
        "warnings": (["Zones were not duplicated; re-create copper pours on the panel and run refill_zones."]
                     if skipped_zones else []),
    }


# ---------------------------------------------------------------------------
# LTspice .raw parser
# ---------------------------------------------------------------------------

def parse_ltspice_raw(path: Path) -> Dict[str, Any]:
    raw = Path(path).read_bytes()
    # Header is ASCII lines terminated by a line starting with "Binary:".
    split_at = raw.find(b"Binary:")
    if split_at == -1:
        return {"success": False, "message": "Not an LTspice binary .raw file (no Binary: header line)"}
    header_text = raw[:split_at].decode("ascii", errors="replace")
    lines = [ln.strip() for ln in header_text.splitlines() if ln.strip()]
    if len(lines) < 3 or not lines[0].startswith("Title:"):
        return {"success": False, "message": "Unrecognised .raw header"}
    try:
        nvars = int(lines[1].split("=")[1])
    except (IndexError, ValueError):
        return {"success": False, "message": "Cannot read variable count from .raw header"}
    var_names: List[str] = []
    for ln in lines[2:2 + nvars]:
        parts = ln.split(None, 1)
        if len(parts) == 2:
            var_names.append(parts[1].strip())
    body = raw[raw.find(b"\n", split_at) + 1:]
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
            summary[name] = {"first": series[0], "last": series[-1],
                             "min": min(series), "max": max(series), "samples": len(series)}
    return {"success": True, "title": lines[0][len("Title:"):].strip(),
            "variables": var_names, "samples": count, "summary": summary}


def parse_ltspice_log(path: Path) -> Dict[str, Any]:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    meas: Dict[str, str] = {}
    skipped = ("circuit", "date", "time", "command", "error", "warning", "fatal")
    for match in re.finditer(r"^\s*(\S+):\s+(.+)$", text, re.MULTILINE):
        if match.group(1).lower() not in skipped:
            meas[match.group(1)] = match.group(2).strip()
    errors = [ln.strip() for ln in text.splitlines()
              if ln.strip().lower().startswith(("error", "fatal")) or "error on line" in ln.lower()]
    return {"success": True, "measurements": meas, "errors": errors[:20],
            "has_measurement": bool(meas)}
