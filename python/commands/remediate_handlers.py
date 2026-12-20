"""MCP handlers for saved-board DRC remediation tools.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).  Pure
file-based logic lives in :mod:`commands.remediate`; these handlers only map
parameters and turn exceptions into structured failures.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from commands import remediate as r

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


class RemediateHandlersMixin:
    def _handle_add_fiducials(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return r.add_fiducials(
                Path(params["boardPath"]),
                positions=params.get("positions"),
                footprint=str(params.get("footprint") or r._DEFAULT_FOOTPRINT),
                layer=str(params.get("layer") or "F.Cu"),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"add_fiducials error: {exc}")
            return _fail(str(exc))

    def _handle_mirror_back_side_text(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return r.mirror_back_side_text(
                Path(params["boardPath"]),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"mirror_back_side_text error: {exc}")
            return _fail(str(exc))

    def _handle_auto_place_footprint_texts(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return r.auto_place_footprint_texts(
                Path(params["boardPath"]),
                clearance_mm=float(params.get("clearanceMm", 0.25)),
                dry_run=bool(params.get("dryRun", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"auto_place_footprint_texts error: {exc}")
            return _fail(str(exc))
