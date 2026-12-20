"""MCP handlers for saved-board layout maintenance tools.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).  All
logic lives in :mod:`commands.board_ops`, which edits the saved
``.kicad_pcb`` file directly (file-based, not through the in-memory pcbnew
board).  The dispatcher guard refuses these commands while IPC owns a live
board (see ``KiCADInterface._BOARD_EDITS_WITHOUT_IPC``); the handlers add
their own KiCad lock-file refusal and atomic writes.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from commands import board_ops as bo

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _board_path(params: Dict[str, Any]) -> Path:
    value = params.get("boardPath")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("boardPath is required")
    return Path(value)


class BoardOpsHandlersMixin:
    def _handle_ripup_net(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return bo.ripup_net(
                _board_path(params),
                params.get("net"),
                include_vias=bool(params.get("includeVias", True)),
                layers=params.get("layers"),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"ripup_net error: {exc}")
            return _fail(str(exc))

    def _handle_resize_net_traces(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return bo.resize_net_traces(
                _board_path(params),
                params.get("net"),
                params.get("widthMm"),
                layers=params.get("layers"),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"resize_net_traces error: {exc}")
            return _fail(str(exc))

    def _handle_remove_zone(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return bo.remove_zone(
                _board_path(params),
                index=params.get("index"),
                net=params.get("net"),
                layer=params.get("layer"),
                all=bool(params.get("all", False)),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"remove_zone error: {exc}")
            return _fail(str(exc))

    def _handle_route_polyline(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return bo.route_polyline(
                _board_path(params),
                params.get("net"),
                params.get("layer"),
                params.get("widthMm"),
                params.get("points"),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"route_polyline error: {exc}")
            return _fail(str(exc))

    def _handle_board_inventory(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return bo.board_inventory(_board_path(params))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"board_inventory error: {exc}")
            return _fail(str(exc))
