"""Placement suggestion (``suggest_placement``): arguments, reply, applying it.

The work is done by ``auto_placement`` on real courtyards. The force model that was here
before took every part as one box around its whole courtyard. A radio module's courtyard
includes the antenna's free area, so its box was as large as the board, no legal solution
existed, and the pairwise pushing ended with parts wedged against the outline.
"""

import logging
from typing import Any, Dict, List

logger = logging.getLogger("kicad_interface")


class PlacementOptimizerCommands:
    """Mixin providing suggest_placement() to ComponentCommands."""

    @staticmethod
    def _opt_resolve_outline(override):
        """Normalise a {x1,y1,x2,y2,unit?} dict to (x1,y1,x2,y2) mm."""
        s = {"inch": 25.4, "mil": 0.0254}.get(override.get("unit", "mm"), 1.0)
        return tuple(float(override[k]) * s for k in ("x1", "y1", "x2", "y2"))

    def suggest_placement(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Propose (and with ``apply`` write) a legal placement derived from the netlist."""
        if not self.board:
            return {
                "success": False,
                "message": "No board is loaded",
                "errorDetails": "Load or create a board first",
            }
        try:
            return self._suggest(params)
        except Exception as e:
            logger.error(f"suggest_placement error: {e}", exc_info=True)
            return {
                "success": False,
                "message": "Failed to suggest a placement, nothing changed",
                "errorDetails": str(e),
            }

    def _suggest(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.auto_placement import AutoPlacer
        from commands.board_layout import LayoutBoard, _corners

        apply = bool(params.get("apply", False))
        fixed = set(params.get("locked") or []) | set(params.get("fixed") or [])
        only = set(params.get("refs") or [])
        area = params.get("bounds") or params.get("board_outline")
        outline = [_corners(self._opt_resolve_outline(area))] if area else None
        gap = max(0.0, float(params.get("margin_mm", 0.3)))

        def movable_of(lb: Any) -> List[str]:
            return [
                n
                for n, p in lb.parts.items()
                if not p.locked and p.ref not in fixed and (not only or p.ref in only)
            ]

        lb = LayoutBoard(self.board, outline, gap)
        movable = movable_of(lb)
        unknown = sorted((fixed | only) - {p.ref for p in lb.parts.values()})
        if unknown:
            return {"success": False, "message": f"Not on the board: {', '.join(unknown)}"}
        if not lb.outline:
            return {
                "success": False,
                "message": "The board has no closed outline (Edge.Cuts), so nothing can be placed",
                "errorDetails": "Call setup_board with a size first.",
            }
        if not movable:
            return {"success": False, "message": "No part to place: all are locked or fixed"}

        turn = params.get("rotate", True) is not False
        angles = [float(a) for a in params.get("rotation_steps") or (0, 90, 180, 270)]
        passes = max(1, min(5, int(params.get("rotation_passes", 3))))
        overlaps_before = len(lb.overlaps())
        lost: List[str] = []
        for try_gap in dict.fromkeys((gap, 0.0)):  # tighter when it does not fit otherwise
            if try_gap != gap:
                lb = LayoutBoard(self.board, outline, try_gap)
                movable = movable_of(lb)
            placer = AutoPlacer(
                lb,
                movable,
                power_nets=list(params.get("power_nets") or []),
                power_weight=float(params.get("power_weight", 3.0)),
                angles=angles if turn else (0.0,),
                seconds=6.0 if try_gap == gap else 3.0,
            )
            before, start, moving = placer.net_length(True), placer.state(), set(movable)
            for name in lb.parts:
                if name not in moving:
                    lb.put(name)
            lost = placer.run(passes)
            if not lost:
                break
        if lost:
            return {
                "success": False,
                "message": f"No room for {', '.join(sorted(lost))}: nothing changed",
                "errorDetails": f"{placer.room_text()}. Enlarge the board (setup_board), remove "
                "parts, or put some on the back.",
                "unplaced": sorted(lost),
            }
        overlaps = lb.overlaps(movable)
        # The proof uses KiCad's own polygons. An overlap between parts that may not move
        # was there before; one that a moved part takes part in must not be written.
        if overlaps:
            pairs = ", ".join(f"{a} and {b}" for a, b, _ in overlaps[:10])
            return {
                "success": False,
                "message": f"The placement found still overlaps ({pairs}): nothing changed",
                "errorDetails": "Raise margin_mm or place these parts with place_parts.",
            }
        after = placer.net_length(True)
        proposals = {
            n: [round(p.x, 3), round(p.y, 3), round(p.angle, 1)]
            for n, p in ((n, lb.parts[n]) for n in movable)
            if (p.x, p.y, p.angle) != start[n]
        }
        if apply:
            lb.write(list(proposals))
        over = [n for n in placer.edges if lb.parts[n].overhang > 0.05]
        inside = "all inside the outline"
        if over:
            inside += f" except {', '.join(over)}, which reach over the edge on purpose"
        return {
            "success": True,
            "applied": apply,
            "proposals": proposals,
            "relations": placer.relation_lines(),
            "score": {
                "hpwl_before_mm": round(before, 1),
                "hpwl_after_mm": round(after, 1),
                "improvement_pct": (round(100 * (before - after) / before, 1) if before else 0.0),
                "overlaps_before": overlaps_before,
                "overlaps_after": 0,
            },
            "message": (
                f"{'Placed' if apply else 'Proposed'} {len(movable)} parts: 0 overlaps "
                f"(before {overlaps_before}), {inside}, "
                f"net length {before:.0f} -> {after:.0f} mm"
            ),
        }
