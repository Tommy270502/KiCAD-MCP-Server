"""MCP handlers for fabrication packaging, verification and assembly drawings.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).
Parameter parsing and exception boundaries live here; the orchestration and
pure verification logic live in :mod:`commands.manufacturing`.  The
kicad-cli runner is the same ``_run_cli`` used by the quality handlers.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict

from commands import manufacturing as m
from commands.quality_handlers import _fail, _run_cli

logger = logging.getLogger("kicad_interface")


def _cli_version() -> str:
    return m.get_cli_version(_run_cli)


class ManufacturingHandlersMixin:
    """Handlers for the ``manufacturing`` tool category."""

    def _handle_export_fab_bundle(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            output_dir = Path(params["outputDir"])
            schematic = params.get("schematicPath")
            schematic_path = Path(schematic) if schematic else None
            include_assembly_drawings = bool(params.get("includeAssemblyDrawings", True))
            include_bom = bool(params.get("includeBom", True))
            zip_bundle = bool(params.get("zip", True))
            force = bool(params.get("force", False))
            return m.export_fab_bundle(
                board_path,
                output_dir,
                schematic_path=schematic_path,
                include_assembly_drawings=include_assembly_drawings,
                include_bom=include_bom,
                zip_bundle=zip_bundle,
                force=force,
                run_cli=_run_cli,
                cli_version=_cli_version(),
                drill_map_supported=m.detect_drill_map_support(_run_cli),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"export_fab_bundle error: {exc}")
            return _fail(str(exc))

    def _handle_verify_fab_package(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            package_dir = Path(params["packageDir"])
            board = params.get("boardPath")
            schematic = params.get("schematicPath")
            return m.verify_fab_package(
                package_dir,
                board_path=Path(board) if board else None,
                schematic_path=Path(schematic) if schematic else None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"verify_fab_package error: {exc}")
            return _fail(str(exc))

    def _handle_export_assembly_drawings(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            output_dir = Path(params["outputDir"])
            sides = params.get("sides")
            if isinstance(sides, str):
                sides = [sides]
            fmt = params.get("format", "svg")
            force = bool(params.get("force", False))
            return m.export_assembly_drawings(
                board_path,
                output_dir,
                sides=sides,
                fmt=fmt,
                force=force,
                run_cli=_run_cli,
                cli_version=_cli_version(),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"export_assembly_drawings error: {exc}")
            return _fail(str(exc))
