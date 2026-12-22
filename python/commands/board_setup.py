"""``setup_board``: outline, fab limits, net classes, pours and mounting holes in one call.

`Plan` checks every argument against the board before anything changes, `apply` does the
work on the loaded board, `read_back` tells what the saved files hold afterwards.
"""

import json
import math
import os
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pcbnew
from commands.auto_placement import is_ground, last_name
from commands.board_layout import NM, outline_polys
from commands.part_placement import mm
from commands.routing import persist_netclass_to_project
from commands.verification import FAB_PROFILES
from utils.board_items import delete_board_item

POUR_NAME = "ground pour"
EXAMPLE = (
    '{"boardPath": "/abs/demo.kicad_pcb", "size": [50, 40], "mountingHoles": '
    '{"size": "M3", "inset": 3.5}, "classes": [{"name": "Power", "nets": ["+3V3", "GND"], '
    '"trackWidth": 0.5}], "groundPour": true}'
)
#: Drill for a screw, as in KiCad's MountingHole library.
HOLES = {"M2": 2.2, "M2.5": 2.7, "M3": 3.2, "M4": 4.3, "M5": 5.3}


class SetupError(ValueError):
    """A call that cannot be carried out; the text says how to fix it."""


def _pair(value: Any, name: str) -> Tuple[float, float]:
    try:
        a, b = (value["x"], value["y"]) if isinstance(value, dict) else value
        a, b = float(a), float(b)
    except (KeyError, TypeError, ValueError):
        raise SetupError(f"{name} {value!r}: write it as [number, number] in mm") from None
    if not (math.isfinite(a) and math.isfinite(b)):
        raise SetupError(f"{name} {value!r}: both numbers must be finite")
    return a, b


def _positive(value: Any, name: str, zero: bool = False) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if not ok or value < 0 or (value == 0 and not zero):
        raise SetupError(f"{name} {value!r}: give a number of mm above 0")
    return float(value)


def fab_rules(fab: str) -> Dict[str, float]:
    """Limits of the fab, and defaults that keep a margin to them."""
    p = FAB_PROFILES[fab]
    drill = max(p["minViaDrillMm"], 0.3)
    ring = p["minViaAnnularRingMm"]
    return {
        "clearance": max(p["minTrackWidthMm"], 0.15),
        "trackWidth": max(p["minTrackWidthMm"], 0.2),
        "viaDiameter": round(drill + 2 * ring, 3),
        "viaDrill": drill,
        "minTrackWidth": max(p["minTrackWidthMm"], 0.15),
        "minViaDiameter": round(p["minViaDrillMm"] + 2 * ring, 3),
        "minViaDrill": p["minViaDrillMm"],
        "holeClearance": 0.2,
        "holeToHoleMin": 0.25,
        "copperEdgeClearance": p["edgeClearanceMm"],
        "maxTraceBend": 45,
    }


class Plan:
    def __init__(self, board: Any, params: Dict[str, Any]):
        self.board = board
        self.notes: List[str] = []
        self._outline(params)
        layers = params.get("layers")
        if layers not in (None, 2, 4):
            raise SetupError(f"layers {layers!r}: use 2 or 4")
        self.layers = int(layers or board.GetCopperLayerCount())
        if self.layers < board.GetCopperLayerCount():
            kept = {pcbnew.F_Cu, pcbnew.B_Cu}
            inner = [
                t
                for t in board.GetTracks()
                if t.GetClass() != "PCB_VIA" and t.GetLayer() not in kept
            ]
            if inner:
                raise SetupError(
                    f"{len(inner)} tracks lie on inner layers: delete them before going to "
                    f"{self.layers} layers"
                )
        fab = params.get("fab") or f"jlcpcb_{4 if self.layers > 2 else 2}layer"
        if fab not in FAB_PROFILES:
            raise SetupError(f"fab {fab!r}: use {' or '.join(sorted(FAB_PROFILES))}")
        self.fab = fab
        self.rules = fab_rules(fab)
        self._nets()
        self._classes(params.get("classes"))
        self._holes(params.get("mountingHoles"))
        self.ground: Optional[str] = None
        if params.get("groundPour"):
            grounds = {n: c for n, c in self.nets.items() if is_ground(n)}
            if grounds:
                self.ground = max(sorted(grounds), key=lambda n: grounds[n])
            else:
                raise SetupError(
                    "groundPour: the board has no ground net (GND, VSS, ...). Run "
                    "sync_schematic_to_board first, or use add_zone with the net you want"
                )

    def _outline(self, params: Dict[str, Any]) -> None:
        old = [pt for poly in outline_polys(self.board) for pt in poly]
        self.new_outline = params.get("size") is not None
        if not self.new_outline:
            if not old:
                raise SetupError(
                    f"size is missing and the board has no outline. Example: {EXAMPLE}"
                )
            if params.get("cornerRadius") is not None or params.get("origin") is not None:
                raise SetupError("cornerRadius and origin need size as well: [width, height] in mm")
            xs, ys = [p[0] for p in old], [p[1] for p in old]
            self.x, self.y = min(xs), min(ys)
            self.width, self.height = max(xs) - self.x, max(ys) - self.y
            self.radius = 0.0
            return
        self.width, self.height = _pair(params["size"], "size")
        _positive(self.width, "size width")
        _positive(self.height, "size height")
        if params.get("origin") is not None:
            self.x, self.y = _pair(params["origin"], "origin")
        elif old:
            self.x, self.y = min(p[0] for p in old), min(p[1] for p in old)
        else:
            self.x, self.y = 100.0, 80.0
        self.radius = _positive(params.get("cornerRadius") or 0, "cornerRadius", zero=True)
        if self.radius * 2 > min(self.width, self.height):
            raise SetupError(f"cornerRadius {mm(self.radius)} is more than half of the short side")

    def _nets(self) -> None:
        self.nets: Dict[str, int] = {}
        for fp in self.board.GetFootprints():
            for pad in fp.Pads():
                name = str(pad.GetNetname())
                if name:
                    self.nets[name] = self.nets.get(name, 0) + 1

    def _find_nets(self, wanted: str, where: str) -> List[str]:
        if wanted in self.nets:
            return [wanted]
        same = [n for n in self.nets if last_name(n) == wanted]
        if same:
            return sorted(same)
        close = [n for n in self.nets if wanted.strip("+/").lower() in n.lower()][:8]
        named = close or sorted(self.nets, key=lambda n: -self.nets[n])[:12]
        raise SetupError(
            f"{where}: no net {wanted!r} on the board. "
            + (f"Nets: {', '.join(named)}" if named else "Run sync_schematic_to_board first")
        )

    def _classes(self, classes: Any) -> None:
        self.classes: List[Dict[str, Any]] = []
        if classes is None:
            return
        if not isinstance(classes, list):
            raise SetupError('classes: give a list such as [{"name": "Power", "nets": ["GND"]}]')
        known = {"name", "nets", "trackWidth", "clearance", "viaDiameter", "viaDrill"}
        taken: Dict[str, str] = {}
        for c in classes:
            if not isinstance(c, dict) or not str(c.get("name") or "").strip():
                raise SetupError(f"classes: {c!r} needs a name")
            unknown = sorted(set(c) - known)
            if unknown:
                raise SetupError(f"class {c['name']}: unknown {', '.join(unknown)}")
            nets: List[str] = []
            for n in c.get("nets") or []:
                nets += [x for x in self._find_nets(str(n), f"class {c['name']}") if x not in nets]
            for n in nets:
                if n in taken:
                    raise SetupError(f"net {n} is in two classes: {taken[n]} and {c['name']}")
                taken[n] = c["name"]
            values = {
                k: _positive(c[k], f"class {c['name']}: {k}") if c.get(k) else self.rules[k]
                for k in ("trackWidth", "clearance", "viaDiameter", "viaDrill")
            }
            for key, limit in (
                ("trackWidth", "minTrackWidth"),
                ("viaDiameter", "minViaDiameter"),
                ("viaDrill", "minViaDrill"),
            ):
                if values[key] < self.rules[limit] - 1e-9:
                    raise SetupError(
                        f"class {c['name']}: {key} {mm(values[key])} is below the limit "
                        f"{mm(self.rules[limit])} set for {self.fab}"
                    )
            if values["viaDiameter"] <= values["viaDrill"]:
                raise SetupError(f"class {c['name']}: viaDiameter must be larger than viaDrill")
            self.classes.append({"name": str(c["name"]).strip(), "nets": nets, **values})

    def _holes(self, holes: Any) -> None:
        self.holes: List[Tuple[float, float]] = []
        self.hole_size = ""
        if not holes:
            return
        if holes is True:
            holes = {}
        if not isinstance(holes, dict):
            raise SetupError('mountingHoles: write {"size": "M3", "inset": 3.5}')
        size = str(holes.get("size") or "M3").upper()
        if size not in HOLES:
            raise SetupError(f"mountingHoles size {size!r}: use {', '.join(HOLES)}")
        inset = _positive(holes.get("inset") or 3.5, "mountingHoles inset")
        if inset < HOLES[size] / 2 + self.rules["copperEdgeClearance"]:
            raise SetupError(f"inset {mm(inset)}: the hole would touch the board edge")
        if 2 * inset + HOLES[size] >= min(self.width, self.height):
            raise SetupError(f"inset {mm(inset)}: the holes would meet on this board size")
        self.hole_size = size
        left, top = self.x + inset, self.y + inset
        right, bottom = self.x + self.width - inset, self.y + self.height - inset
        self.holes = [(left, top), (right, top), (right, bottom), (left, bottom)]

    def lines(self) -> List[str]:
        r = self.rules
        out = [
            (
                f"Outline {mm(self.width)} x {mm(self.height)} mm, corner radius {mm(self.radius)}, "
                f"top left ({mm(self.x)}, {mm(self.y)}), {self.layers} copper layers"
                if self.new_outline
                else f"Outline stays: {mm(self.width)} x {mm(self.height)} mm, "
                f"{self.layers} copper layers"
            ),
            f"Rules for {self.fab}: clearance {mm(r['clearance'])}, track {mm(r['trackWidth'])} "
            f"(min {mm(r['minTrackWidth'])}), via {mm(r['viaDiameter'])}/{mm(r['viaDrill'])}, "
            f"copper to edge {mm(r['copperEdgeClearance'])}, corners of 45° at most",
        ]
        for c in self.classes:
            out.append(
                f"Class {c['name']}: track {mm(c['trackWidth'])}, nets {', '.join(c['nets'])}"
            )
        if self.ground:
            out.append(f"Ground pour of {self.ground} on both outer layers")
        if self.holes:
            out.append(f"{len(self.holes)} {self.hole_size} holes in the corners")
        return out


def _must(result: Dict[str, Any], what: str) -> None:
    if not result.get("success"):
        why = result.get("errorDetails") or result.get("message")
        raise RuntimeError(f"{what}: {why}")


def apply(plan: Plan, iface: Any) -> List[str]:
    """Change the loaded board and its project files; raises when a step fails.

    The caller puts board and files back after an exception. Returns warnings.
    """
    board = plan.board
    warnings: List[str] = []
    if plan.layers != board.GetCopperLayerCount():
        board.SetCopperLayerCount(plan.layers)
    if plan.new_outline:
        shape = {
            "x": plan.x,
            "y": plan.y,
            "width": plan.width,
            "height": plan.height,
            "cornerRadius": plan.radius,
            "unit": "mm",
        }
        name = "rounded_rectangle" if plan.radius else "rectangle"
        done = iface.board_commands.replace_board_outline({"shape": name, "params": shape})
        _must(done, "outline")
    done = iface.design_rule_commands.set_design_rules(dict(plan.rules))
    _must(done, "design rules")
    warnings += done.get("warnings") or []
    # set_design_rules saves the Default class' track and via, not its clearance.
    pro_path = project_files(str(board.GetFileName()))[0]
    kept = persist_netclass_to_project(pro_path, "Default", {"clearance": plan.rules["clearance"]})
    if not kept.get("persisted"):
        raise RuntimeError(f"net class Default was not saved: {kept.get('warning')}")
    default = board.GetDesignSettings().m_NetSettings.GetDefaultNetclass()
    default.SetClearance(int(round(plan.rules["clearance"] * NM)))
    for c in plan.classes:
        done = iface.routing_commands.create_netclass(dict(c))
        _must(done, f"net class {c['name']}")
        if not done.get("persisted"):
            raise RuntimeError(
                f"net class {c['name']} was not saved: "
                f"{done.get('warning') or 'the project file could not be written'}"
            )
        if done.get("netsNotAssigned"):
            raise RuntimeError(
                f"net class {c['name']}: not assigned {', '.join(done['netsNotAssigned'])}"
            )
    if plan.holes:
        warnings += _mounting_holes(plan, iface.footprint_library)
    if plan.ground:
        _pours(plan)
    return warnings


def _mounting_holes(plan: Plan, library: Any) -> List[str]:
    """Holes that are on the board move to the corners first, missing ones are added."""
    board = plan.board
    there = [
        fp
        for fp in board.GetFootprints()
        if "MountingHole" in str(fp.GetFPID().GetUniStringLibId())
    ]
    there.sort(key=lambda fp: str(fp.GetReference()))
    warnings = []
    if len(there) > len(plan.holes):
        extra = ", ".join(str(fp.GetReference()) for fp in there[len(plan.holes) :])
        warnings.append(f"more holes on the board than corners: {extra} stay where they are")
    lib_id = f"MountingHole:MountingHole_{HOLES[plan.hole_size]:g}mm_{plan.hole_size}"
    used = {str(fp.GetReference()) for fp in board.GetFootprints()}
    for i, (x, y) in enumerate(plan.holes):
        if i < len(there):
            fp = there[i]
            size = f"{HOLES[plan.hole_size]:g}mm"
            if size not in str(fp.GetFPID().GetUniStringLibId()):
                warnings.append(f"{fp.GetReference()} keeps its own size {fp.GetFPIDAsString()}")
        else:
            found = library.find_footprint(lib_id)
            fp = pcbnew.FootprintLoad(*found) if found else None
            if fp is None:
                raise RuntimeError(f"mounting holes: footprint {lib_id} is not in the libraries")
            fp.SetFPID(pcbnew.LIB_ID(*lib_id.split(":", 1)))
            n = next(k for k in range(1, 1000) if f"MH{k}" not in used)
            used.add(f"MH{n}")
            fp.SetReference(f"MH{n}")
            # Only the board has it: a later sync must not take it for a deleted part.
            fp.SetAttributes(
                fp.GetAttributes()
                | pcbnew.FP_BOARD_ONLY
                | pcbnew.FP_EXCLUDE_FROM_BOM
                | pcbnew.FP_EXCLUDE_FROM_POS_FILES
            )
            board.Add(fp)
        fp.SetPosition(pcbnew.VECTOR2I(int(round(x * NM)), int(round(y * NM))))
        fp.SetLocked(True)
    return warnings


def _pours(plan: Plan) -> None:
    """One zone per outer layer over the whole board, in place of those of an earlier call.

    KiCad keeps the fill off the board edge and out of rule areas, those inside a
    footprint (antenna) included, so the zone itself can be the plain rectangle.
    """
    board = plan.board
    old = [z for z in board.Zones() if str(z.GetZoneName()).startswith(POUR_NAME)]
    for zone in old:
        delete_board_item(board, zone)
    net = board.FindNet(plan.ground)
    if net is None:
        raise RuntimeError(f"ground pour: net {plan.ground} not found")
    x1, y1, x2, y2 = plan.x, plan.y, plan.x + plan.width, plan.y + plan.height
    for layer, side in ((pcbnew.F_Cu, "front"), (pcbnew.B_Cu, "back")):
        zone = pcbnew.ZONE(board)
        zone.SetLayer(layer)
        zone.SetNet(net)
        zone.SetZoneName(f"{POUR_NAME} {side}")
        zone.SetMinThickness(int(0.2 * NM))
        zone.SetLocalClearance(int(0.2 * NM))
        zone.SetPadConnection(pcbnew.ZONE_CONNECTION_THERMAL)
        outline = zone.Outline()
        outline.NewOutline()
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            outline.Append(pcbnew.VECTOR2I(int(round(x * NM)), int(round(y * NM))))
        board.Add(zone)


def project_files(board_path: str) -> List[str]:
    """The files beside the board that ``apply`` writes."""
    return [str(Path(board_path).with_suffix(s)) for s in (".kicad_pro", ".kicad_dru")]


def read_back(board_path: str) -> List[str]:
    """What the saved files hold now, read from disk."""
    from commands import quality as q

    tree = q.parse_sexp(Path(board_path))
    out = []
    edge = q.board_outline(tree)
    if edge.get("found"):
        x1, y1, x2, y2 = edge["bbox"]
        head = f"Outline {mm(x2 - x1)} x {mm(y2 - y1)} mm, top left ({mm(x1)}, {mm(y1)})"
    else:
        head = "Outline: not verified: it could not be read from the file"
    layer_rows = q.child(tree, "layers") or []
    copper = sum(
        1 for r in layer_rows if isinstance(r, list) and len(r) > 1 and str(r[1]).endswith(".Cu")
    )
    out.append(f"{head}, {copper} copper layers")

    pro_path, dru_path = project_files(board_path)
    try:
        with open(pro_path, encoding="utf-8") as fh:
            pro = json.load(fh)
    except (OSError, ValueError) as exc:
        out.append(f"Rules and net classes: not verified: {exc}")
        pro = {}
    rules = ((pro.get("board") or {}).get("design_settings") or {}).get("rules") or {}
    if pro:
        out.append(
            "Limits: "
            + ", ".join(
                f"{label} {mm(rules[key])}" if key in rules else f"{label} not set"
                for label, key in (
                    ("clearance", "min_clearance"),
                    ("track", "min_track_width"),
                    ("via", "min_via_diameter"),
                    ("drill", "min_through_hole_diameter"),
                    ("copper to edge", "min_copper_edge_clearance"),
                )
            )
        )
    bend = False
    if os.path.isfile(dru_path):
        with open(dru_path, encoding="utf-8") as fh:
            bend = "track_angle" in fh.read()
    out.append(f"Corner limit 45°: {'set' if bend else 'NOT found in the rule file'}")
    settings = pro.get("net_settings") or {}
    members: Dict[str, List[str]] = {}
    for net, names in (settings.get("netclass_assignments") or {}).items():
        for name in names if isinstance(names, list) else [names]:
            members.setdefault(str(name), []).append(net)
    for c in settings.get("classes") or []:
        name = str(c.get("name"))
        nets = members.get(name)
        out.append(
            f"Class {name}: track {mm(c.get('track_width') or 0)}, "
            f"clearance {mm(c.get('clearance') or 0)}, "
            f"via {mm(c.get('via_diameter') or 0)}/{mm(c.get('via_drill') or 0)}"
            + (f", nets {', '.join(sorted(nets))}" if nets else "")
        )
    zones: Counter = Counter()
    for node in q.top_level(tree, "zone"):
        net = q.net_name(node)
        if net:
            layers = [str(i) for i in (q.child(node, "layers") or [])[1:]]
            layers = layers or [str(q.atom(node, "layer", 1) or "?")]
            zones[f"{net} on {', '.join(layers)}"] += 1
    if zones:
        out.append(f"Pours (unfilled until refill_zones): {'; '.join(sorted(zones))}")
    holes = [
        f"{fp['reference']} ({mm(fp['at'][0])}, {mm(fp['at'][1])})"
        for fp in q.board_footprints(tree)
        if "MountingHole" in str(fp["lib_id"]) and fp["at"]
    ]
    if holes:
        out.append(f"Mounting holes, locked: {', '.join(holes)}")
    return out
