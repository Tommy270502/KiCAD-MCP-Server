"""MCP handlers for the read-only libcheck structure audits.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).  The
pure analysis lives in :mod:`commands.libcheck`; every handler is read-only
and never opens, saves or modifies a design file.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Optional

from commands import libcheck as lc

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {
        "success": False,
        "message": message,
        "coverage": {"scope": "libcheck handler", "error": message},
        **extra,
    }


class LibcheckHandlersMixin:
    def _handle_audit_stackup(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return lc.audit_stackup(Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"audit_stackup error: {exc}")
            return _fail(str(exc))

    def _handle_audit_library_tables(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path: Optional[Path] = (
                Path(params["boardPath"]) if params.get("boardPath") else None
            )
            schematic_path: Optional[Path] = (
                Path(params["schematicPath"]) if params.get("schematicPath") else None
            )
            return lc.audit_library_tables(Path(params["projectPath"]), board_path, schematic_path)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"audit_library_tables error: {exc}")
            return _fail(str(exc))

    def _handle_validate_board_file(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return lc.validate_board_file(Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"validate_board_file error: {exc}")
            return _fail(str(exc))
