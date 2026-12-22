"""Cross-file verification and fabrication-rule audits.

Pure, file-based analysis used by :mod:`commands.verification_handlers`:

* ``verify_netlist_consistency`` — schematic netlist (exported by kicad-cli)
  versus board footprint pads: references, pin/pad numbers and per-pin nets.
* ``audit_fab_rules`` — conservative prototype DFM checks on a saved board:
  track width, via drill/annular ring, PTH/NPTH pad drills, board bbox versus a
  profile limit, copper-to-edge clearance (Edge.Cuts bbox approximation), and
  a drill histogram for quoting.
* ``audit_trace_current`` — compares routed minimum segment width per net
  against the IPC-2221 curve fit already implemented in
  :func:`commands.quality.calculate_trace_width`.
* ``verify_bom_coverage`` — BOM designators versus board footprint references.

Every result carries an explicit ``coverage`` dict naming what was checked
and what was not.  Heuristic and bbox approximations are labelled as such.
Fab profiles are conservative starting assumptions, not authoritative vendor
specifications; every threshold is overridable.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from commands import quality as q

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _positive_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    number = _num(value)
    if number is None or number <= 0:
        return None
    return number


def _round(value: Optional[float], digits: int = 4) -> Optional[float]:
    return round(value, digits) if value is not None else None


# ---------------------------------------------------------------------------
# Netlist export parsing / schematic-vs-board comparison
# ---------------------------------------------------------------------------


def normalize_net_name(raw: Any) -> str:
    """Normalise a net name for comparison.

    Empty strings, ``no-net`` variants and KiCad's ``unconnected-*`` pseudo
    nets all mean "this pin is not connected to a net".  Real names are
    trimmed only; case is preserved.  Raw values are always reported in
    mismatch entries.
    """
    if raw is None:
        return ""
    name = str(raw).strip()
    if not name:
        return ""
    lowered = name.lower()
    if lowered in ("no-net", "no net", "nonet", "<no net>", "none"):
        return ""
    if lowered.startswith("unconnected-"):
        return ""
    return name


def parse_netlist_export(root: Any) -> Dict[str, Dict[str, Any]]:
    """Parse a KiCad S-expression netlist into ``{ref: {footprint, pins}}``.

    Handles the ``kicadsexpr`` layout where ``(components (comp (ref ...)))``
    carries the references and ``(nets (net (name ...) (node (ref)(pin))))``
    carries the pin-to-net mapping, as well as an older/nested layout where
    ``(pin (num ...) (net ...))`` is a child of ``(comp ...)``.
    """
    comps: Dict[str, Dict[str, Any]] = {}

    def entry_for(ref: str) -> Dict[str, Any]:
        return comps.setdefault(ref, {"footprint": "", "pins": {}})

    for container in q.top_level(root, "components"):
        for comp in q.children(container, "comp"):
            ref = q.atom(comp, "ref", 1)
            if ref is None or str(ref).strip() == "":
                continue
            entry = entry_for(str(ref).strip())
            footprint = q.atom(comp, "footprint", 1)
            if footprint:
                entry["footprint"] = str(footprint)
            for pin in q.children(comp, "pin"):
                num = q.atom(pin, "num", 1)
                if num is None and len(pin) > 1 and isinstance(pin[1], str):
                    num = pin[1]
                if num is None or str(num).strip() == "":
                    continue
                entry["pins"][str(num).strip()] = q.net_name(pin)

    for container in q.top_level(root, "nets"):
        for net in q.children(container, "net"):
            name: Any = q.atom(net, "name", 1)
            if name is None:
                name_child = q.child(net, "name")
                if isinstance(name_child, list) and len(name_child) > 1:
                    name = name_child[1]
            if name is None and len(net) > 1 and isinstance(net[1], str):
                name = net[1]
            net_label = "" if name is None else str(name)
            for node in q.children(net, "node"):
                ref = q.atom(node, "ref", 1)
                pin = q.atom(node, "pin", 1)
                if ref is None or pin is None:
                    continue
                ref_s, pin_s = str(ref).strip(), str(pin).strip()
                if not ref_s or not pin_s:
                    continue
                entry_for(ref_s)["pins"][pin_s] = net_label

    return comps


def board_pin_map(footprints: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``quality.board_footprints`` output -> ``{ref: {lib_id, pads, board_only}}`` map.

    Unnumbered pads (mechanical/mounting holes) are skipped: they cannot be
    matched to a schematic pin number.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for fp in footprints:
        ref = str(fp.get("reference") or "").strip()
        if not ref:
            continue
        entry = out.setdefault(ref, {"lib_id": fp.get("lib_id", ""), "pads": {}})
        entry["board_only"] = "board_only" in (fp.get("attributes") or [])
        for pad in fp.get("pads") or []:
            number = str(pad.get("number") or "").strip()
            if not number:
                continue
            entry["pads"][number] = pad.get("net") or ""
    return out


def compare_netlist_and_board(
    netlist: Dict[str, Dict[str, Any]],
    board: Dict[str, Dict[str, Any]],
    limit: int = 100,
) -> Dict[str, Any]:
    """Compare parsed netlist components with board footprints.

    Both mappings are ``{reference: {"pins"/"pads": {number: raw_net}, ...}}``
    (``parse_netlist_export`` and ``board_pin_map`` produce this shape).
    Pure function: no file or kicad-cli access, so it can be tested directly.
    """
    limit = max(1, int(limit))
    netlist_refs = set(netlist)
    board_refs = set(board)
    only_in_schematic = sorted(netlist_refs - board_refs)
    # Tooling holes, logos: the board says itself that the schematic does not have them.
    only_on_board = sorted(
        ref for ref in board_refs - netlist_refs if not board[ref].get("board_only")
    )

    mismatches: List[Dict[str, Any]] = []
    for ref in only_in_schematic:
        mismatches.append({"kind": "only_in_schematic", "reference": ref})
    for ref in only_on_board:
        mismatches.append({"kind": "only_on_board", "reference": ref})

    pin_number_mismatches = 0
    pin_net_mismatches = 0
    pins_compared = 0

    for ref in sorted(netlist_refs & board_refs):
        n_comp = netlist.get(ref) or {}
        b_comp = board.get(ref) or {}
        n_raw = n_comp.get("pins") or {}
        b_raw = b_comp.get("pads")
        if b_raw is None:
            b_raw = b_comp.get("pins") or {}
        netlist_pins = {str(k): v for k, v in n_raw.items() if str(k).strip() != ""}
        board_pads = {str(k): v for k, v in b_raw.items() if str(k).strip() != ""}

        n_numbers = set(netlist_pins)
        b_numbers = set(board_pads)
        if n_numbers != b_numbers:
            pin_number_mismatches += 1
            mismatches.append(
                {
                    "kind": "pin_number_mismatch",
                    "reference": ref,
                    "board_only": sorted(b_numbers - n_numbers),
                    "netlist_only": sorted(n_numbers - b_numbers),
                }
            )
        for pin in sorted(n_numbers & b_numbers):
            pins_compared += 1
            raw_netlist = netlist_pins.get(pin)
            raw_board = board_pads.get(pin)
            if normalize_net_name(raw_netlist) != normalize_net_name(raw_board):
                pin_net_mismatches += 1
                mismatches.append(
                    {
                        "kind": "net_mismatch",
                        "reference": ref,
                        "pin": pin,
                        "netlist_net": "" if raw_netlist is None else str(raw_netlist),
                        "board_net": "" if raw_board is None else str(raw_board),
                    }
                )

    total = len(mismatches)
    shown = mismatches[:limit]
    return {
        "verdict": "ok" if total == 0 else "issues",
        "summary": {
            "netlist_components": len(netlist),
            "board_footprints": len(board),
            "refs_only_in_schematic": len(only_in_schematic),
            "refs_only_on_board": len(only_on_board),
            "pin_number_mismatches": pin_number_mismatches,
            "pin_net_mismatches": pin_net_mismatches,
            "pins_compared": pins_compared,
            "total_mismatches": total,
            "mismatches_shown": len(shown),
        },
        "only_in_schematic": only_in_schematic,
        "only_on_board": only_on_board,
        "mismatches": shown,
        "total_mismatches": total,
        "truncated": total > len(shown),
        "pins_compared": pins_compared,
    }


# ---------------------------------------------------------------------------
# Fabrication-rule profiles and audit
# ---------------------------------------------------------------------------

# Conservative starting assumptions for common prototype 2-layer / 4-layer
# capabilities.  These are NOT authoritative current vendor specifications;
# confirm against the fabricator's capability page and override below.
FAB_PROFILES: Dict[str, Dict[str, float]] = {
    "jlcpcb_2layer": {
        "minTrackWidthMm": 0.127,
        "minViaDrillMm": 0.3,
        "minViaAnnularRingMm": 0.15,
        "minPthDrillMm": 0.3,
        "minNpthDrillMm": 0.5,
        "edgeClearanceMm": 0.3,
        "maxBoardWidthMm": 100.0,
        "maxBoardHeightMm": 100.0,
    },
    "jlcpcb_4layer": {
        "minTrackWidthMm": 0.1,
        "minViaDrillMm": 0.2,
        "minViaAnnularRingMm": 0.15,
        "minPthDrillMm": 0.2,
        "minNpthDrillMm": 0.5,
        "edgeClearanceMm": 0.3,
        "maxBoardWidthMm": 100.0,
        "maxBoardHeightMm": 100.0,
    },
}

_FAB_PROFILE_SOURCE = (
    "Conservative starting assumptions for common prototype 2-layer/4-layer "
    "fabrication capabilities, not authoritative current vendor specs. Verify "
    "against the fabricator's current capability page before ordering; every "
    "threshold can be overridden via the 'overrides' argument."
)


def _drill_key(diameter: float) -> str:
    return str(round(diameter, 3))


def _pad_drill_values(drill_node: Any) -> Tuple[List[float], bool]:
    """Return (numeric drill dimensions, is_oval/slot) from a pad (drill ...)."""
    if not isinstance(drill_node, list):
        return [], False
    is_oval = False
    values: List[float] = []
    for item in drill_node[1:]:
        if isinstance(item, list):
            continue
        if str(item) == "oval":
            is_oval = True
            continue
        number = _num(item)
        if number is not None:
            values.append(number)
    if len(values) > 1:
        is_oval = True
    return values, is_oval


def audit_fab_rules(
    board_path: Path,
    profile_name: str = "jlcpcb_2layer",
    overrides: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """File-based DFM audit against a conservative, overridable threshold set."""
    if profile_name not in FAB_PROFILES:
        return {
            "success": False,
            "message": f"Unknown fab profile {profile_name!r}. Available: {sorted(FAB_PROFILES)}",
        }
    thresholds = dict(FAB_PROFILES[profile_name])
    if overrides is not None:
        if not isinstance(overrides, dict):
            return {"success": False, "message": "overrides must be an object of numeric thresholds"}
        unknown = sorted(set(overrides) - set(thresholds))
        if unknown:
            return {
                "success": False,
                "message": f"Unknown threshold override(s): {unknown}. Allowed: {sorted(thresholds)}",
            }
        for key, raw_value in overrides.items():
            value = _positive_number(raw_value)
            if value is None:
                return {
                    "success": False,
                    "message": f"Override {key!r} must be a positive number of millimetres",
                }
            thresholds[key] = value

    board = q.parse_sexp(Path(board_path))
    issues: List[Dict[str, Any]] = []
    eps = 1e-9
    drill_histogram: Dict[str, int] = {}

    def record_drill(diameter: float) -> None:
        key = _drill_key(diameter)
        drill_histogram[key] = drill_histogram.get(key, 0) + 1

    # -- tracks -------------------------------------------------------------
    tracks = q.board_tracks(board)
    track_widths = [t["width"] for t in tracks if t["width"] > 0]
    min_track_width = min(track_widths) if track_widths else None
    tracks_below_min = 0
    for track in tracks:
        width = track["width"]
        if width <= 0:
            issues.append(
                {
                    "kind": "track_width_unreadable",
                    "severity": "warning",
                    "detail": "Track segment has no readable width field.",
                    "net": track["net"],
                    "layer": track["layer"],
                    "start": track["start"],
                    "end": track["end"],
                }
            )
            continue
        if width < thresholds["minTrackWidthMm"] - eps:
            tracks_below_min += 1
            issues.append(
                {
                    "kind": "track_width_below_min",
                    "severity": "error",
                    "detail": f"Track segment {width:.4f} mm on net {track['net']!r} is narrower "
                    f"than the profile minimum {thresholds['minTrackWidthMm']} mm.",
                    "net": track["net"],
                    "layer": track["layer"],
                    "width_mm": round(width, 4),
                    "required_mm": thresholds["minTrackWidthMm"],
                    "start": track["start"],
                    "end": track["end"],
                }
            )

    # -- vias ---------------------------------------------------------------
    via_nodes = q.top_level(board, "via")
    via_drills: List[float] = []
    via_annular_rings: List[float] = []
    for via in via_nodes:
        at = q.coords(via, "at")
        size = _num(q.atom(via, "size", 1))
        drill = _num(q.atom(via, "drill", 1))
        net = q.net_name(via)
        if drill is not None and drill > 0:
            via_drills.append(drill)
            record_drill(drill)
        if size is None or drill is None or drill <= 0:
            issues.append(
                {
                    "kind": "via_geometry_incomplete",
                    "severity": "warning",
                    "detail": "Via has no readable size/drill; drill and annular ring not checked.",
                    "at": at[:2] if at else None,
                    "net": net,
                }
            )
            continue
        if drill < thresholds["minViaDrillMm"] - eps:
            issues.append(
                {
                    "kind": "via_drill_below_min",
                    "severity": "error",
                    "detail": f"Via drill {drill:.4f} mm is smaller than the profile minimum "
                    f"{thresholds['minViaDrillMm']} mm.",
                    "at": at[:2] if at else None,
                    "net": net,
                    "drill_mm": round(drill, 4),
                    "size_mm": round(size, 4),
                    "required_mm": thresholds["minViaDrillMm"],
                }
            )
        annular = (size - drill) / 2.0
        via_annular_rings.append(annular)
        if annular < thresholds["minViaAnnularRingMm"] - eps:
            issues.append(
                {
                    "kind": "via_annular_ring_below_min",
                    "severity": "error",
                    "detail": f"Via annular ring {annular:.4f} mm (size {size:.4f}, drill {drill:.4f}) "
                    f"is smaller than the profile minimum {thresholds['minViaAnnularRingMm']} mm.",
                    "at": at[:2] if at else None,
                    "net": net,
                    "annular_ring_mm": round(annular, 4),
                    "size_mm": round(size, 4),
                    "drill_mm": round(drill, 4),
                    "required_mm": thresholds["minViaAnnularRingMm"],
                }
            )

    # -- pads: drills, copper boxes for edge clearance ----------------------
    pad_count = 0
    pth_count = 0
    npth_count = 0
    pth_drills: List[float] = []
    npth_drills: List[float] = []
    slot_count = 0
    copper_boxes: List[Tuple[Dict[str, Any], List[float], str]] = []

    for fp in q.top_level(board, "footprint"):
        fp_at = q.coords(fp, "at") or [0.0, 0.0]
        ref = q.prop(fp, "Reference") or ""
        for pad in q.children(fp, "pad"):
            pad_count += 1
            number = str(pad[1]) if len(pad) > 1 else ""
            pad_type = str(pad[2]) if len(pad) > 2 else ""
            net = q.net_name(pad)

            drill_vals, is_slot = _pad_drill_values(q.child(pad, "drill"))
            if drill_vals:
                tool = min(drill_vals)
                if is_slot:
                    slot_count += 1
                record_drill(tool)
                if pad_type == "np_thru_hole":
                    npth_count += 1
                    npth_drills.append(tool)
                    required = thresholds["minNpthDrillMm"]
                else:
                    pth_count += 1
                    pth_drills.append(tool)
                    required = thresholds["minPthDrillMm"]
                if tool < required - eps:
                    issues.append(
                        {
                            "kind": "pad_drill_below_min",
                            "severity": "error",
                            "detail": f"Pad {ref}.{number} ({pad_type or 'drilled'}) drill "
                            f"{tool:.4f} mm is smaller than the profile minimum {required} mm.",
                            "reference": ref,
                            "pad": number,
                            "pad_type": pad_type,
                            "net": net,
                            "drill_mm": round(tool, 4),
                            "drill_dimensions_mm": [round(v, 4) for v in drill_vals],
                            "slot": is_slot,
                            "required_mm": required,
                        }
                    )
            elif pad_type in ("thru_hole", "np_thru_hole"):
                if pad_type == "np_thru_hole":
                    npth_count += 1
                else:
                    pth_count += 1
                issues.append(
                    {
                        "kind": "pad_drill_unreadable",
                        "severity": "warning",
                        "detail": f"Pad {ref}.{number} is {pad_type} but has no readable drill field.",
                        "reference": ref,
                        "pad": number,
                        "pad_type": pad_type,
                    }
                )

            pad_at = q.coords(pad, "at") or [0.0, 0.0]
            size_node = q.child(pad, "size")
            pad_w = pad_h = 0.0
            if isinstance(size_node, list) and len(size_node) >= 3:
                pad_w = _num(size_node[1]) or 0.0
                pad_h = _num(size_node[2]) or 0.0
            cx = float(fp_at[0]) + float(pad_at[0])
            cy = float(fp_at[1]) + float(pad_at[1])
            box = [cx - pad_w / 2.0, cy - pad_h / 2.0, cx + pad_w / 2.0, cy + pad_h / 2.0]
            copper_boxes.append(
                (
                    {
                        "item": "pad",
                        "reference": ref,
                        "pad": number,
                        "net": net,
                        "at": [round(cx, 4), round(cy, 4)],
                    },
                    box,
                    f"Pad {ref}.{number}",
                )
            )

    # via boxes for edge clearance
    for via in via_nodes:
        at = q.coords(via, "at")
        if not at:
            continue
        size = _num(q.atom(via, "size", 1)) or 0.0
        half = size / 2.0
        cx, cy = float(at[0]), float(at[1])
        box = [cx - half, cy - half, cx + half, cy + half]
        copper_boxes.append(
            (
                {"item": "via", "net": q.net_name(via), "at": [round(cx, 4), round(cy, 4)]},
                box,
                f"Via on net {q.net_name(via)!r} at ({cx:.3f}, {cy:.3f})",
            )
        )

    # track endpoint boxes for edge clearance (dedupe shared endpoints)
    seen_endpoints = set()
    for track in tracks:
        half = (track["width"] / 2.0) if track["width"] > 0 else 0.0
        for point in (track["start"], track["end"]):
            key = (
                round(point[0], 3),
                round(point[1], 3),
                round(track["width"], 4),
                track["layer"],
                track["net"],
            )
            if key in seen_endpoints:
                continue
            seen_endpoints.add(key)
            cx, cy = float(point[0]), float(point[1])
            box = [cx - half, cy - half, cx + half, cy + half]
            copper_boxes.append(
                (
                    {
                        "item": "track_endpoint",
                        "net": track["net"],
                        "layer": track["layer"],
                        "at": [round(cx, 4), round(cy, 4)],
                        "width_mm": round(track["width"], 4),
                    },
                    box,
                    f"Track endpoint on net {track['net']!r} at ({cx:.3f}, {cy:.3f})",
                )
            )

    # -- outline: board size + copper-to-edge ------------------------------
    outline = q.board_outline(board)
    outline_found = bool(outline.get("found"))
    board_dimensions: Optional[List[float]] = None
    min_edge_clearance: Optional[float] = None
    if not outline_found:
        issues.append(
            {
                "kind": "outline_missing",
                "severity": "error",
                "detail": "No Edge.Cuts outline found; board size and copper-to-edge "
                "clearance cannot be checked.",
            }
        )
    else:
        ox0, oy0, ox1, oy1 = outline["bbox"]
        board_w, board_h = ox1 - ox0, oy1 - oy0
        board_dimensions = [round(board_w, 3), round(board_h, 3)]
        if (
            board_w > thresholds["maxBoardWidthMm"] + eps
            or board_h > thresholds["maxBoardHeightMm"] + eps
        ):
            issues.append(
                {
                    "kind": "board_exceeds_profile_size",
                    "severity": "warning",
                    "detail": f"Board bbox {board_w:.2f} x {board_h:.2f} mm exceeds the profile's "
                    f"prototype-tier assumption {thresholds['maxBoardWidthMm']} x "
                    f"{thresholds['maxBoardHeightMm']} mm; confirm pricing/capability with the fab.",
                    "board_mm": board_dimensions,
                    "max_mm": [
                        thresholds["maxBoardWidthMm"],
                        thresholds["maxBoardHeightMm"],
                    ],
                }
            )
        edge_required = thresholds["edgeClearanceMm"]
        for descriptor, box, label in copper_boxes:
            clearance = min(box[0] - ox0, box[1] - oy0, ox1 - box[2], oy1 - box[3])
            min_edge_clearance = (
                clearance if min_edge_clearance is None else min(min_edge_clearance, clearance)
            )
            if clearance < edge_required - eps:
                if clearance < 0:
                    detail = (
                        f"{label} extends {-clearance:.3f} mm outside the Edge.Cuts bounding box "
                        f"(required clearance {edge_required} mm; bbox approximation)."
                    )
                else:
                    detail = (
                        f"{label} is {clearance:.3f} mm from the Edge.Cuts bounding box "
                        f"(required clearance {edge_required} mm; bbox approximation)."
                    )
                issues.append(
                    {
                        "kind": "copper_to_edge",
                        "severity": "error",
                        "detail": detail,
                        "clearance_mm": round(clearance, 4),
                        "required_mm": edge_required,
                        **descriptor,
                    }
                )

    errors = [i for i in issues if i.get("severity") == "error"]
    verdict = "FAIL" if errors else ("REVIEW" if issues else "PASS")

    measurements = {
        "tracks": len(tracks),
        "min_track_width_mm": _round(min_track_width),
        "tracks_below_min_width": tracks_below_min,
        "vias": len(via_nodes),
        "min_via_drill_mm": _round(min(via_drills) if via_drills else None),
        "min_via_annular_ring_mm": _round(min(via_annular_rings) if via_annular_rings else None),
        "pads": pad_count,
        "pth_pads": pth_count,
        "npth_pads": npth_count,
        "min_pth_drill_mm": _round(min(pth_drills) if pth_drills else None),
        "min_npth_drill_mm": _round(min(npth_drills) if npth_drills else None),
        "slots": slot_count,
        "drill_histogram_mm": dict(
            sorted(drill_histogram.items(), key=lambda kv: float(kv[0]))
        ),
        "distinct_drill_sizes": len(drill_histogram),
        "outline_found": outline_found,
        "board_mm": board_dimensions,
        "min_copper_to_edge_mm": _round(min_edge_clearance),
    }

    return {
        "success": True,
        "verdict": verdict,
        "issues": issues,
        "measurements": measurements,
        "profile": {
            "name": profile_name,
            "thresholds": thresholds,
            "source": "conservative_starting_assumptions",
        },
        "coverage": {
            "profile": profile_name,
            "profile_source": _FAB_PROFILE_SOURCE,
            "assumptions": "Thresholds are conservative starting points for prototype "
            "2-layer/4-layer capability; override them for the actual fab/process.",
            "checked": [
                "minimum track segment width",
                "minimum via drill and via annular ring (size - drill) / 2",
                "minimum PTH/NPTH pad drill (including oval slot minimum dimension)",
                "board bounding box versus profile maximum dimensions (warning)",
                "copper-to-edge clearance for pads, vias and track endpoints "
                "(Edge.Cuts bounding-box approximation)",
                "drill diameter histogram for fab quoting",
            ],
            "skipped_checks": [
                "trace-to-trace spacing geometry (pairwise copper clearance; deferred to DRC)",
                "silkscreen line width and silkscreen clearance",
                "hole-to-hole and copper-to-hole spacing",
                "solder-mask, impedance and stackup compatibility",
                "pad rotation in copper-to-edge boxes and non-rectangular outline edges",
            ],
            "notes": [
                "Edge clearance uses the Edge.Cuts bounding box, not true polygon edges: "
                "non-rectangular outlines can produce false positives or negatives.",
                "Pad and via boxes ignore footprint/pad rotation; pad sizes are used as-is.",
                "Board size is compared with a prototype-tier bbox assumption and reported "
                "as a warning (REVIEW), not a hard fail.",
                "Drill histogram records each pad/via drill (smallest dimension for oval "
                "slots); it is not a fabrication drill-file inspection.",
                "Errors (missing outline, width/drill/ring/edge violations) yield FAIL; "
                "warnings yield REVIEW; otherwise PASS.",
            ],
        },
    }


# ---------------------------------------------------------------------------
# Trace-current audit (reuses quality.py IPC-2221 curve fit)
# ---------------------------------------------------------------------------

_INNER_LAYER_RE = re.compile(r"^In\d+\.Cu$")


def _is_inner_copper_layer(layer: str) -> bool:
    if layer in ("F.Cu", "B.Cu"):
        return False
    return bool(_INNER_LAYER_RE.match(layer)) or layer.endswith(".Cu")


def _board_has_inner_layers(board: Any, tracks: List[Dict[str, Any]]) -> bool:
    for track in tracks:
        if _is_inner_copper_layer(track.get("layer", "")):
            return True
    layers_node = q.child(board, "layers")

    def walk(node: Any) -> bool:
        if not isinstance(node, list):
            return False
        for item in node:
            if isinstance(item, list):
                if walk(item):
                    return True
            elif isinstance(item, str) and _is_inner_copper_layer(item):
                return True
        return False

    return walk(layers_node) if layers_node is not None else False


def audit_trace_current(
    board_path: Path,
    net_currents: Optional[Dict[str, Any]],
    copper_oz: float = 1.0,
    temp_rise_c: float = 10.0,
    layer_class: str = "external",
    safety_factor: float = 1.4,
) -> Dict[str, Any]:
    """Compare routed minimum segment width per net against IPC-2221 required width.

    Width-from-current uses :func:`commands.quality.calculate_trace_width`
    directly (IPC-2221 curve fit ``I = k * dT^0.44 * A^0.725``, inverted, with
    the safety factor applied to the cross-section area).  No separate formula
    is invented here.
    """
    if not isinstance(net_currents, dict) or not net_currents:
        return {
            "success": False,
            "message": "netCurrents must be a non-empty object mapping net name to current in amps",
        }
    currents: Dict[str, float] = {}
    for net, raw_current in net_currents.items():
        net_name = str(net).strip()
        current = _positive_number(raw_current)
        if not net_name or current is None:
            return {
                "success": False,
                "message": f"Invalid current for net {net!r}: each net needs a positive number of amps",
            }
        currents[net_name] = current
    if layer_class not in ("external", "internal"):
        return {"success": False, "message": "layerClass must be 'external' or 'internal'"}
    copper = _positive_number(copper_oz)
    temp_rise = _positive_number(temp_rise_c)
    safety = _positive_number(safety_factor)
    if copper is None or copper not in q.COPPER_THICKNESS_MM:
        return {"success": False, "message": "copperOz must be 0.5, 1 or 2"}
    if temp_rise is None:
        return {"success": False, "message": "tempRiseC must be greater than 0"}
    if safety is None:
        return {"success": False, "message": "safetyFactor must be greater than 0"}

    board = q.parse_sexp(Path(board_path))
    tracks = q.board_tracks(board)
    fps = q.board_footprints(board)
    has_inner = _board_has_inner_layers(board, tracks)
    pad_nets = {p["net"] for fp in fps for p in fp.get("pads", []) if p.get("net")}
    tracks_by_net: Dict[str, List[Dict[str, Any]]] = {}
    for track in tracks:
        if track.get("net"):
            tracks_by_net.setdefault(track["net"], []).append(track)
    board_nets = set(tracks_by_net) | pad_nets

    required_cache: Dict[Tuple[str, str], Optional[float]] = {}

    def required_width(current: float, cls: str) -> Optional[float]:
        key = (str(current), cls)
        if key not in required_cache:
            result = q.calculate_trace_width(
                current, copper, temp_rise, cls, safety
            )
            required_cache[key] = (
                result.get("min_width_mm") if result.get("success") else None
            )
        return required_cache[key]

    per_net: Dict[str, Dict[str, Any]] = {}
    issues: List[Dict[str, Any]] = []
    eps = 1e-9

    for net in sorted(currents):
        current = currents[net]
        segments = tracks_by_net.get(net, [])
        if not segments:
            cls = layer_class
            req = required_width(current, cls)
            per_net[net] = {
                "currentA": current,
                "requiredWidthMm": req,
                "routedMinWidthMm": None,
                "ok": False,
                "segmentsBelow": 0,
                "segments": 0,
                "layerClasses": [cls],
            }
            kind = "net_not_found" if net not in board_nets else "net_without_segments"
            detail = (
                f"Net {net!r} was not found on the board (no pads or tracks); cannot verify "
                f"{current} A routing."
                if kind == "net_not_found"
                else f"Net {net!r} exists on the board but has no routed segments; cannot verify "
                f"{current} A routing."
            )
            issues.append(
                {
                    "kind": kind,
                    "net": net,
                    "currentA": current,
                    "requiredWidthMm": req,
                    "detail": detail,
                }
            )
            continue

        widths: List[float] = []
        below_count = 0
        class_requirements: Dict[str, Optional[float]] = {}
        layers_used = set()
        for seg in segments:
            layer = seg.get("layer", "")
            layers_used.add(layer)
            cls = (
                "external" if layer in ("F.Cu", "B.Cu") else "internal"
            ) if has_inner else layer_class
            req_seg = required_width(current, cls)
            class_requirements[cls] = req_seg
            width = seg.get("width", 0.0) or 0.0
            widths.append(width)
            if width <= 0 or (req_seg is not None and width < req_seg - eps):
                below_count += 1

        routed_min = min(widths) if widths else None
        req_values = [r for r in class_requirements.values() if r is not None]
        required = max(req_values) if req_values else None
        ok = below_count == 0 and routed_min is not None and routed_min > 0
        per_net[net] = {
            "currentA": current,
            "requiredWidthMm": required,
            "routedMinWidthMm": _round(routed_min),
            "ok": bool(ok),
            "segmentsBelow": below_count,
            "segments": len(segments),
            "layers": sorted(layers_used),
            "layerClasses": sorted(class_requirements),
        }
        if not ok:
            issues.append(
                {
                    "kind": "trace_too_narrow_for_current",
                    "net": net,
                    "currentA": current,
                    "requiredWidthMm": required,
                    "routedMinWidthMm": _round(routed_min),
                    "segmentsBelow": below_count,
                    "detail": f"Net {net!r} carries {current} A but has {below_count} segment(s) "
                    f"below the required {required} mm (routed minimum {_round(routed_min)} mm).",
                }
            )

    verdict = "ok" if not issues and all(entry["ok"] for entry in per_net.values()) else "issues"
    return {
        "success": True,
        "verdict": verdict,
        "per_net": per_net,
        "issues": issues,
        "coverage": {
            "formula": "IPC-2221 curve fit I = k * dT^0.44 * A^0.725 inverted via "
            "commands.quality.calculate_trace_width (k = 0.048 external, 0.024 internal; "
            "A in square mils; the safety factor scales the required cross-section area).",
            "model": "Minimum trace width only; IPC-2221's internal model is a historical "
            "free-air chart fit. Prefer IPC-2152 optimisation for power pours and derate for "
            "high ambient or poor airflow.",
            "parameters": {
                "copperOz": copper,
                "tempRiseC": temp_rise,
                "layerClass": layer_class,
                "safetyFactor": safety,
            },
            "boardHasInnerLayers": has_inner,
            "layer_assignment": (
                "Board has inner copper layers: F.Cu/B.Cu segments use the external formula "
                "and inner copper segments use the internal formula."
                if has_inner
                else f"Board has no inner copper layers: every segment uses layerClass={layer_class!r}."
            ),
            "nets_requested": len(currents),
            "nets_routed_on_board": sum(1 for v in per_net.values() if v["segments"] > 0),
            "limits": [
                "DC steady-state only; no thermal coupling, ambient or airflow model beyond "
                "the chosen temperature rise.",
                "Vias are not modeled (no via current capacity or via count); only routed "
                "segments are compared.",
                "Zones/copper pours are ignored; only segment widths are checked.",
                "Compares minimum segment width per net; pad neck-downs and thermal reliefs "
                "are not modeled.",
            ],
            "note": "Each net is compared against the minimum routed segment width; any "
            "segment below its layer's required width is counted in segmentsBelow.",
        },
    }


# ---------------------------------------------------------------------------
# BOM coverage audit
# ---------------------------------------------------------------------------

_DESIGNATOR_SPLIT_RE = re.compile(r"[,;\s]+")


def _split_designators(raw: Any) -> List[str]:
    return [part for part in _DESIGNATOR_SPLIT_RE.split(str(raw or "").strip()) if part]


def verify_bom_coverage(board_path: Path, bom_path: Path) -> Dict[str, Any]:
    """Compare BOM designators with board footprint references.

    Reuses :func:`commands.quality.parse_bom_csv`; designators inside one cell
    may be separated by commas, semicolons or whitespace.  BOM quantities are
    read from the Quantity/Qty column when present.  Footprints the board marks
    do-not-populate or excluded from the BOM are not expected in it.
    """
    board_path, bom_path = Path(board_path), Path(bom_path)
    bom_coverage: Dict[str, Any] = {
        "bom_parser": "commands.quality.parse_bom_csv",
        "designator_separators": "commas, semicolons and whitespace",
        "quantity_column": "Quantity/Qty parsed when present; a row quantity must equal "
        "its designator count (flags quantity > 1 not mapped to multiple designators)",
        "dnp": "Footprints the board marks do-not-populate or excluded from the BOM are "
        "listed in left_out_on_board, not as missing; no DNP column of the BOM is read.",
    }
    if not bom_path.is_file():
        return {
            "success": True,
            "verdict": "INCOMPLETE",
            "message": f"BOM file not readable: {bom_path}",
            "missing_from_bom": [],
            "missing_from_board": [],
            "duplicate_refs": [],
            "coverage": {
                **bom_coverage,
                "bom": "unreadable",
                "board": "not compared",
                "note": "Verdict INCOMPLETE: cannot compare references without a readable BOM.",
            },
        }
    try:
        parsed = q.parse_bom_csv(bom_path)
    except Exception as exc:  # noqa: BLE001 - reported as INCOMPLETE evidence
        return {
            "success": True,
            "verdict": "INCOMPLETE",
            "message": f"BOM could not be parsed: {exc}",
            "missing_from_bom": [],
            "missing_from_board": [],
            "duplicate_refs": [],
            "coverage": {
                **bom_coverage,
                "bom": "parse failed",
                "board": "not compared",
                "note": "Verdict INCOMPLETE: cannot compare references without a readable BOM.",
            },
        }
    if not parsed.get("success"):
        return {
            "success": True,
            "verdict": "INCOMPLETE",
            "message": parsed.get("message", "BOM could not be read"),
            "missing_from_bom": [],
            "missing_from_board": [],
            "duplicate_refs": [],
            "coverage": {
                **bom_coverage,
                "bom": "parse failed",
                "board": "not compared",
                "note": "Verdict INCOMPLETE: cannot compare references without a readable BOM.",
            },
        }

    board = q.parse_sexp(board_path)
    fps = q.board_footprints(board)
    board_ref_counts: Dict[str, int] = {}
    for fp in fps:
        ref = str(fp.get("reference") or "").strip()
        if ref:
            board_ref_counts[ref] = board_ref_counts.get(ref, 0) + 1
    board_refs = set(board_ref_counts)
    duplicate_board_refs = sorted(
        ref for ref, count in board_ref_counts.items() if count > 1
    )

    bom_ref_rows: Dict[str, int] = {}
    duplicate_refs: set = set()
    row_issues: List[Dict[str, Any]] = []
    rows_report: List[Dict[str, Any]] = []
    for index, row in enumerate(parsed.get("rows") or [], start=1):
        raw_designator = row.get("designator", "")
        refs = _split_designators(raw_designator)
        qty_raw = str(row.get("quantity") or "").strip()
        quantity: Optional[int] = None
        if qty_raw:
            qty_number = _num(qty_raw)
            if qty_number is None or not float(qty_number).is_integer():
                row_issues.append(
                    {
                        "kind": "unparseable_quantity",
                        "row": index,
                        "raw": qty_raw,
                        "detail": f"Row {index} quantity {qty_raw!r} is not an integer.",
                    }
                )
            else:
                quantity = int(qty_number)
        if not refs:
            row_issues.append(
                {
                    "kind": "row_without_designator",
                    "row": index,
                    "detail": f"BOM row {index} has no designator.",
                }
            )
        for ref in refs:
            if ref in bom_ref_rows:
                duplicate_refs.add(ref)
            else:
                bom_ref_rows[ref] = index
        if quantity is not None and refs and quantity != len(refs):
            row_issues.append(
                {
                    "kind": "quantity_designator_count_mismatch",
                    "row": index,
                    "designators": refs,
                    "quantity": quantity,
                    "designator_count": len(refs),
                    "detail": f"BOM row {index} quantity {quantity} does not match its "
                    f"{len(refs)} designator(s): {', '.join(refs)}.",
                }
            )
        if quantity is not None and quantity <= 0:
            row_issues.append(
                {
                    "kind": "nonpositive_quantity",
                    "row": index,
                    "quantity": quantity,
                    "detail": f"BOM row {index} quantity must be positive.",
                }
            )
        rows_report.append(
            {
                "row": index,
                "designators": refs,
                "quantity": quantity,
                "quantity_raw": qty_raw,
                "value": row.get("value", ""),
                "footprint": row.get("footprint", ""),
            }
        )

    bom_refs = set(bom_ref_rows)
    left_out = {
        str(fp["reference"]).strip()
        for fp in fps
        if {"dnp", "exclude_from_bom"} & set(fp["attributes"])
    }
    missing_from_bom = sorted(board_refs - bom_refs - left_out)
    missing_from_board = sorted(bom_refs - board_refs)

    issues: List[Dict[str, Any]] = []
    for ref in missing_from_bom:
        issues.append(
            {
                "kind": "missing_from_bom",
                "reference": ref,
                "detail": f"Board footprint {ref} has no designator in the BOM.",
            }
        )
    for ref in missing_from_board:
        issues.append(
            {
                "kind": "missing_from_board",
                "reference": ref,
                "detail": f"BOM designator {ref} has no footprint on the board.",
            }
        )
    for ref in sorted(duplicate_refs):
        issues.append(
            {
                "kind": "duplicate_bom_designator",
                "reference": ref,
                "detail": f"Designator {ref} appears in more than one BOM row or cell.",
            }
        )
    for ref in duplicate_board_refs:
        issues.append(
            {
                "kind": "duplicate_board_reference",
                "reference": ref,
                "detail": f"Reference {ref} appears on {board_ref_counts[ref]} board footprints.",
            }
        )
    issues.extend(row_issues)
    quantity_issues = [
        issue
        for issue in row_issues
        if issue["kind"]
        in ("quantity_designator_count_mismatch", "unparseable_quantity", "nonpositive_quantity")
    ]

    return {
        "success": True,
        "verdict": "ok" if not issues else "issues",
        "missing_from_bom": missing_from_bom,
        "missing_from_board": missing_from_board,
        "left_out_on_board": sorted(left_out),
        "duplicate_refs": sorted(duplicate_refs),
        "duplicate_board_refs": duplicate_board_refs,
        "quantity_issues": quantity_issues,
        "rows": rows_report,
        "issues": issues,
        "summary": {
            "board_footprints": len(fps),
            "board_designators": len(board_refs),
            "bom_rows": len(parsed.get("rows") or []),
            "bom_designators": len(bom_refs),
            "missing_from_bom": len(missing_from_bom),
            "missing_from_board": len(missing_from_board),
            "duplicate_refs": len(duplicate_refs),
            "quantity_issues": len(quantity_issues),
        },
        "coverage": {
            **bom_coverage,
            "columns": parsed.get("columns"),
            "board_footprints": len(fps),
            "bom_rows": len(parsed.get("rows") or []),
            "note": "Designators are split on commas, semicolons and whitespace because "
            "parse_bom_csv returns the raw Designator cell. Board references come from "
            "footprint Reference properties. DNP is not inferred; quantity checks compare "
            "a row's numeric Quantity/Qty value with its expanded designator count.",
        },
    }
