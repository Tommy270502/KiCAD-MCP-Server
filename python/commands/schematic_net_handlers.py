"""MCP handlers for schematic bus, junction and net-rename authoring.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).  Pure
logic and S-expression editing live in :mod:`commands.schematic_net`; this
module only resolves parameters and filenames.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from commands import schematic_net as sn
from utils.points import as_point

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _opt_float(params: Dict[str, Any], key: str, default: float) -> float:
    value = params.get(key)
    return default if value is None else float(value)


def _schematic_path(params: Dict[str, Any]) -> Tuple[Optional[Path], Optional[Dict[str, Any]]]:
    raw = params.get("schematicPath")
    if not raw:
        return None, _fail("schematicPath is required")
    path = Path(str(raw))
    if not path.is_file():
        return None, _fail(f"Schematic not found: {path}")
    return path, None


class SchematicNetHandlersMixin:
    def _handle_add_bus(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.add_bus(
                path,
                params.get("points"),
                grid_mm=_opt_float(params, "gridMm", sn.DEFAULT_GRID_MM),
                snap=bool(params.get("snap", True)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"add_bus error: {exc}")
            return _fail(str(exc))

    def _handle_add_bus_entry(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.add_bus_entry(
                path,
                params.get("x"),
                params.get("y"),
                size_x=_opt_float(params, "sizeX", sn.DEFAULT_BUS_ENTRY_SIZE_MM),
                size_y=_opt_float(params, "sizeY", sn.DEFAULT_BUS_ENTRY_SIZE_MM),
                snap=bool(params.get("snap", True)),
                grid_mm=_opt_float(params, "gridMm", sn.DEFAULT_GRID_MM),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"add_bus_entry error: {exc}")
            return _fail(str(exc))

    def _handle_delete_bus(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.delete_bus(
                path,
                as_point(params.get("start")),
                as_point(params.get("end")),
                tolerance_mm=_opt_float(params, "toleranceMm", sn.DEFAULT_DELETE_TOLERANCE_MM),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"delete_bus error: {exc}")
            return _fail(str(exc))

    def _handle_list_buses(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.list_buses(path)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"list_buses error: {exc}")
            return _fail(str(exc))

    def _handle_add_junction(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.add_junction(path, params.get("x"), params.get("y"))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"add_junction error: {exc}")
            return _fail(str(exc))

    def _handle_rename_schematic_net(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            path, error = _schematic_path(params)
            if error:
                return error
            return sn.rename_schematic_net(
                path,
                params.get("oldName"),
                params.get("newName"),
                label_types=params.get("labelTypes"),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"rename_schematic_net error: {exc}")
            return _fail(str(exc))
