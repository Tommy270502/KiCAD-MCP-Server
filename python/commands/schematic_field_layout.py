"""
Schematic field-placement commands.

Tools:
  - set_schematic_property_position:          move one Reference/Value field
  - batch_set_schematic_property_positions:   move many fields in one file read/write
  - autoplace_schematic_fields:               auto-position Ref/Value fields beside each part,
                                              clear of wires, labels and other parts

This module is self-contained: it gathers the enriched component/label data it needs
(body bounding boxes, field positions, pin tips) directly from the schematic + PinLocator,
rather than depending on the output shape of other handlers.
"""

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from commands.pin_locator import PinLocator
from commands.schematic import SchematicLoadError, SchematicManager
from commands.schematic_field_placer import place_names
from commands.schematic_text_utils import (
    _extract_property_justify,
    _extract_property_position,
    _extract_property_visible,
    _extract_symbol_transform,
    _find_placed_symbol_block,
    _format_justify_label,
    _move_property_in_block,
    _normalize_angle,
    effective_field_justification,
    is_multiple_of_90,
    sheet_angle_to_stored_angle,
    stored_angle_to_drawn_angle,
)

logger = logging.getLogger("kicad_interface")

_GRID = 1.27  # 50-mil KiCad schematic grid (mm)
_BODY_PAD_MM = 1.27

# ── Enriched data gathering (replicates list_schematic_components' fork enrichment) ──


def _gather_components(
    schematic, sch_path: Path, raw_content: str, locator: PinLocator
) -> List[Dict[str, Any]]:
    """Build enriched component dicts: position, value, libId, pins, body_bbox, ref/value_field."""
    components: List[Dict[str, Any]] = []
    for symbol in schematic.symbol:
        if not hasattr(symbol.property, "Reference"):
            continue
        ref = symbol.property.Reference.value
        if ref.startswith("_TEMPLATE"):
            continue
        lib_id = symbol.lib_id.value if hasattr(symbol, "lib_id") else ""
        value = symbol.property.Value.value if hasattr(symbol.property, "Value") else ""
        position = symbol.at.value if hasattr(symbol, "at") else [0, 0, 0]

        comp: Dict[str, Any] = {
            "reference": ref,
            "libId": lib_id,
            "value": value,
            "position": {"x": float(position[0]), "y": float(position[1])},
            "rotation": float(position[2]) if len(position) > 2 else 0,
        }

        block_text, _, _ = _find_placed_symbol_block(raw_content, ref)
        if block_text:
            ref_pos = _extract_property_position(block_text, "Reference")
            if ref_pos:
                ref_pos["visible"] = _extract_property_visible(block_text, "Reference")
                comp["ref_field"] = ref_pos
            val_pos = _extract_property_position(block_text, "Value")
            if val_pos:
                val_pos["visible"] = _extract_property_visible(block_text, "Value")
                comp["value_field"] = val_pos

        try:
            all_pins = locator.get_all_symbol_pins(sch_path, ref)
            if all_pins:
                pins_def = locator.get_symbol_pins(sch_path, lib_id) or {}
                pin_list = []
                for pin_num, coords in all_pins.items():
                    pin_info = {"number": pin_num, "position": {"x": coords[0], "y": coords[1]}}
                    if pin_num in pins_def:
                        pin_info["name"] = pins_def[pin_num].get("name", pin_num)
                    pin_list.append(pin_info)
                comp["pins"] = pin_list
                xs = [p["position"]["x"] for p in pin_list]
                ys = [p["position"]["y"] for p in pin_list]
                comp["body_bbox"] = {
                    "x_min": min(xs) - _BODY_PAD_MM,
                    "y_min": min(ys) - _BODY_PAD_MM,
                    "x_max": max(xs) + _BODY_PAD_MM,
                    "y_max": max(ys) + _BODY_PAD_MM,
                }
        except Exception:
            pass  # pin lookup is best-effort

        components.append(comp)
    return components


def _gather_labels(schematic) -> List[Dict[str, Any]]:
    """Net + global labels as {type, name, position, angle}."""
    labels = []
    for attr, kind in (("label", "net"), ("global_label", "global")):
        for lbl in getattr(schematic, attr, []):
            if not hasattr(lbl, "value"):
                continue
            pos = lbl.at.value if hasattr(lbl, "at") and hasattr(lbl.at, "value") else [0, 0, 0]
            labels.append(
                {
                    "type": kind,
                    "name": lbl.value,
                    "position": {"x": float(pos[0]), "y": float(pos[1])},
                    "angle": float(pos[2]) if len(pos) > 2 else 0,
                }
            )
    return labels


def _resolve_and_move_property(
    block_text: str,
    property_name: str,
    x: float,
    y: float,
    angle: Optional[float],
    visible: bool,
) -> Optional[Tuple[str, Optional[Dict[str, float]], Dict[str, Any]]]:
    """Convert sheet-absolute *angle* (or preserve existing), rewrite the property,
    and compute its stored angle, drawn angle, and effective justification.

    Returns ``(new_block, old_pos, orientation_info)`` or ``None`` if *property_name*
    was not found in *block_text*.
    """
    old_pos = _extract_property_position(block_text, property_name)
    sym_rot, sym_mirror = _extract_symbol_transform(block_text)

    if angle is None:
        stored_angle = _normalize_angle(old_pos["angle"]) if old_pos is not None else 0
    else:
        stored_angle = sheet_angle_to_stored_angle(float(angle), sym_rot, sym_mirror)

    new_block, n_subs = _move_property_in_block(
        block_text, property_name, x, y, stored_angle, visible
    )
    if n_subs == 0:
        return None

    drawn_angle = stored_angle_to_drawn_angle(stored_angle, sym_rot, sym_mirror)
    stored_h, stored_v = _extract_property_justify(new_block, property_name)
    eff_justify = effective_field_justification(
        stored_h, stored_v, stored_angle, sym_rot, sym_mirror
    )
    orientation_info: Dict[str, Any] = {
        "stored_angle": stored_angle,
        "drawn_angle": drawn_angle,
        "effective_justify": eff_justify,
        "stored_justify": {"horizontal": stored_h, "vertical": stored_v},
        "symbol_rotation": _normalize_angle(sym_rot),
        "symbol_mirror": sym_mirror,
    }
    return new_block, old_pos, orientation_info


class SchematicFieldLayoutCommands:
    """Handlers for schematic field placement."""

    def set_schematic_property_position(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Move a symbol's Reference or Value property field to a new coordinate.

        ``angle``, when provided, is the desired sheet-absolute text angle
        (0 = horizontal, 90 = vertical) and is converted to KiCad's symbol-local
        stored angle. When ``angle`` is omitted, the field's existing stored angle
        is preserved.
        """
        logger.info("Setting schematic property position")
        try:
            schematic_path = params.get("schematicPath")
            reference = params.get("reference")
            property_name = params.get("property")
            x = params.get("x")
            y = params.get("y")
            angle = params.get("angle")
            visible = params.get("visible", True)

            if not all([schematic_path, reference, property_name, x is not None, y is not None]):
                return {
                    "success": False,
                    "message": "Missing required parameters: schematicPath, reference, property, x, y",
                }
            if property_name not in ("Reference", "Value"):
                return {"success": False, "message": "property must be 'Reference' or 'Value'"}
            if angle is not None and not is_multiple_of_90(angle):
                return {
                    "success": False,
                    "message": f"angle must be a multiple of 90 degrees (got {angle})",
                }

            sch_path = Path(schematic_path)
            if not sch_path.exists():
                return {"success": False, "message": f"Schematic not found: {schematic_path}"}

            content = sch_path.read_text(encoding="utf-8")
            block_text, block_start, block_end = _find_placed_symbol_block(content, reference)
            if block_text is None:
                return {
                    "success": False,
                    "message": f"Component '{reference}' not found in schematic",
                }

            moved = _resolve_and_move_property(
                block_text, property_name, x, y, angle, bool(visible)
            )
            if moved is None:
                return {
                    "success": False,
                    "message": f"Property '{property_name}' not found in {reference}",
                }
            new_block, old_pos, info = moved

            new_content = content[:block_start] + new_block + content[block_end + 1 :]
            sch_path.write_bytes(new_content.encode("utf-8"))

            old_str = (
                f"({old_pos['x']}, {old_pos['y']}, {old_pos['angle']}°)" if old_pos else "unknown"
            )
            eff_label = _format_justify_label(
                info["effective_justify"]["horizontal"], info["effective_justify"]["vertical"]
            )
            return {
                "success": True,
                "message": (
                    f"Moved {reference}.{property_name} from {old_str} to ({x}, {y}) "
                    f"(stored_angle={info['stored_angle']}°, drawn_angle={info['drawn_angle']}°, "
                    f"effective_justify={eff_label})"
                ),
                "reference": reference,
                "property": property_name,
                "x": x,
                "y": y,
                "visible": bool(visible),
                **info,
            }
        except Exception as e:
            logger.error(f"Error setting property position: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def batch_set_schematic_property_positions(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Batch-move Reference/Value property fields for many components in one read/write."""
        logger.info("Batch setting schematic property positions")
        try:
            schematic_path = params.get("schematicPath")
            updates = params.get("updates", [])

            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            if not updates:
                return {"success": False, "message": "updates list is required"}

            sch_path = Path(schematic_path)
            if not sch_path.exists():
                return {"success": False, "message": f"Schematic not found: {schematic_path}"}

            content = sch_path.read_text(encoding="utf-8")
            applied: List[Dict[str, Any]] = []
            failed: List[Dict[str, Any]] = []

            for upd in updates:
                reference = upd.get("reference")
                property_name = upd.get("property")
                x = upd.get("x")
                y = upd.get("y")
                angle = upd.get("angle")
                visible = upd.get("visible", True)

                if not reference or not property_name or x is None or y is None:
                    failed.append(
                        {
                            "reference": reference,
                            "property": property_name,
                            "reason": "Missing required fields: reference, property, x, y",
                        }
                    )
                    continue
                if property_name not in ("Reference", "Value"):
                    failed.append(
                        {
                            "reference": reference,
                            "property": property_name,
                            "reason": "property must be 'Reference' or 'Value'",
                        }
                    )
                    continue
                if angle is not None and not is_multiple_of_90(angle):
                    failed.append(
                        {
                            "reference": reference,
                            "property": property_name,
                            "reason": f"angle must be a multiple of 90 degrees (got {angle})",
                        }
                    )
                    continue

                block_text, block_start, block_end = _find_placed_symbol_block(content, reference)
                if block_text is None:
                    failed.append(
                        {
                            "reference": reference,
                            "property": property_name,
                            "reason": f"Component '{reference}' not found in schematic",
                        }
                    )
                    continue

                moved = _resolve_and_move_property(
                    block_text, property_name, x, y, angle, bool(visible)
                )
                if moved is None:
                    failed.append(
                        {
                            "reference": reference,
                            "property": property_name,
                            "reason": f"Property '{property_name}' not found in {reference} block",
                        }
                    )
                    continue
                new_block, _, info = moved

                content = content[:block_start] + new_block + content[block_end + 1 :]
                applied.append(
                    {
                        "reference": reference,
                        "property": property_name,
                        "x": x,
                        "y": y,
                        "angle": info["drawn_angle"],
                        "visible": bool(visible),
                        **info,
                    }
                )

            if applied:
                sch_path.write_bytes(content.encode("utf-8"))

            return {
                "success": len(failed) == 0,
                "applied": applied,
                "failed": failed,
                "applied_count": len(applied),
                "failed_count": len(failed),
            }
        except Exception as e:
            logger.error(f"Error in batch_set_schematic_property_positions: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}

    def autoplace_schematic_fields(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Put Reference and Value beside each part, clear of wires, labels and other parts."""
        logger.info("Auto-placing schematic fields")
        try:
            schematic_path = params.get("schematicPath")
            references = params.get("references")
            clearance = float(params.get("clearance", _GRID))

            if not schematic_path:
                return {"success": False, "message": "schematicPath is required"}
            sch_path = Path(schematic_path)
            if not sch_path.exists():
                return {"success": False, "message": f"Schematic not found: {schematic_path}"}
            try:
                SchematicManager.load_schematic(schematic_path)
            except SchematicLoadError as e:
                return e.to_response()

            placed = place_names(
                sch_path, lambda ref, unit: not references or ref in references, clearance
            )
            message = (
                f"Auto-placed fields for {placed['parts']} component(s) "
                f"({placed['fields']} fields updated)."
            )
            result = {
                "success": True,
                "message": message,
                "updated_count": placed["fields"],
                "failed_count": 0,
                "failed": [],
            }
            if placed["crowded"]:
                result["crowded"] = placed["crowded"]
                result["message"] += (
                    f" No free place beside {', '.join(placed['crowded'])}: move these parts "
                    "or their wires apart, then run this again."
                )
            return result

        except Exception as e:
            logger.error(f"Error in autoplace_schematic_fields: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return {"success": False, "message": str(e)}
