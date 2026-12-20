"""MCP handlers for cross-file verification and fabrication audits.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``).  Pure
analysis lives in :mod:`commands.verification`; this module only wires
parameters, the kicad-cli netlist export (in a temporary directory) and error
handling.  All four tools are read-only: they never write the design or
project files.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from commands import quality as q
from commands import verification as v
from utils.kicad_cli import resolve_kicad_cli
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _run_cli(args: List[str], timeout: int = 300) -> Dict[str, Any]:
    cli = resolve_kicad_cli()
    if not cli:
        return _fail("kicad-cli not found; set KICAD_CLI or install KiCad")
    try:
        proc = subprocess.run(
            [cli, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
    except subprocess.TimeoutExpired:
        return _fail(f"kicad-cli timed out after {timeout}s: {args}")
    except OSError as exc:
        return _fail(f"Failed to run kicad-cli: {exc}")
    return {
        "success": proc.returncode == 0,
        "returncode": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }


class VerificationHandlersMixin:
    # -- netlist export helper -------------------------------------------
    def _export_netlist_sexp(self, schematic_path: Path) -> Dict[str, Any]:
        """Export the schematic netlist to a temp dir and parse components/pins.

        Tries the legacy ``--format python`` first (as check_pin_map does) and
        falls back to ``--format kicadsexpr``, the S-expression netlist format
        supported by current kicad-cli releases (10.x rejects ``python`` with
        "Invalid format").  Never writes next to the schematic.
        """
        cli = resolve_kicad_cli()
        if not cli:
            return {
                "success": False,
                "unavailable": True,
                "message": "kicad-cli not found; set KICAD_CLI or install KiCad",
            }
        with tempfile.TemporaryDirectory() as tmp:
            netlist = Path(tmp) / "netlist.net"
            last_error = "netlist export produced no file"
            for fmt in ("python", "kicadsexpr"):
                if netlist.exists():
                    netlist.unlink()
                run = _run_cli(
                    [
                        "sch",
                        "export",
                        "netlist",
                        "-o",
                        str(netlist),
                        "--format",
                        fmt,
                        str(schematic_path),
                    ]
                )
                if run.get("success") and netlist.exists() and netlist.stat().st_size > 0:
                    try:
                        parsed = v.parse_netlist_export(q.parse_sexp(netlist))
                    except Exception as exc:  # noqa: BLE001 - try the next format
                        last_error = f"{fmt}: netlist parse failed: {exc}"
                        continue
                    return {
                        "success": True,
                        "format": fmt,
                        "components": parsed,
                    }
                detail = run.get("message")
                if not detail:
                    detail = (run.get("stderr") or run.get("stdout") or "").strip()[-300:]
                last_error = f"{fmt}: {detail or 'export failed'}"
            return {"success": False, "message": last_error}

    # -- tools ------------------------------------------------------------
    def _handle_verify_netlist_consistency(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            schematic_path = Path(params["schematicPath"])
            limit = int(params.get("limit", 100))
            if limit < 1:
                limit = 1
            if not board_path.is_file():
                return _fail(f"Board not found: {board_path}")
            try:
                board_fps = q.board_footprints(q.parse_sexp(board_path))
            except Exception as exc:  # noqa: BLE001
                return _fail(f"Board could not be parsed: {exc}")
            board_map = v.board_pin_map(board_fps)

            export = self._export_netlist_sexp(schematic_path)
            if not export.get("success"):
                detail = export.get("message", "netlist export failed")
                state = "unavailable" if export.get("unavailable") else "failed/unavailable"
                return {
                    "success": True,
                    "verdict": "INCOMPLETE",
                    "message": f"Schematic netlist could not be produced: {detail}",
                    "summary": {
                        "netlist_components": None,
                        "board_footprints": len(board_map),
                        "refs_only_in_schematic": None,
                        "refs_only_on_board": None,
                        "pin_number_mismatches": None,
                        "pin_net_mismatches": None,
                        "pins_compared": 0,
                        "total_mismatches": None,
                        "mismatches_shown": 0,
                    },
                    "only_in_schematic": [],
                    "only_on_board": [],
                    "mismatches": [],
                    "total_mismatches": 0,
                    "truncated": False,
                    "coverage": {
                        "method": "kicad-cli sch export netlist (S-expression) compared "
                        "against board footprint pad nets",
                        "netlist": state,
                        "detail": detail,
                        "board_footprints": len(board_map),
                        "note": "Verdict INCOMPLETE: the schematic netlist could not be "
                        "produced, so no consistency claim is made. Never reported as ok.",
                    },
                }

            components = export.get("components") or {}
            compared = v.compare_netlist_and_board(components, board_map, limit=limit)
            fmt = export.get("format", "kicadsexpr")
            return {
                "success": True,
                "verdict": compared["verdict"],
                "summary": compared["summary"],
                "only_in_schematic": compared["only_in_schematic"],
                "only_on_board": compared["only_on_board"],
                "mismatches": compared["mismatches"],
                "total_mismatches": compared["total_mismatches"],
                "truncated": compared["truncated"],
                "coverage": {
                    "method": f"kicad-cli sch export netlist --format {fmt} (S-expression) "
                    "compared against board footprint pad nets",
                    "netlist": "checked",
                    "format": fmt,
                    "netlist_components": len(components),
                    "board_footprints": len(board_map),
                    "pins_compared": compared["pins_compared"],
                    "normalization": "net names trimmed; empty, 'no-net' and 'unconnected-*' "
                    "treated as unconnected (raw values reported in mismatches)",
                    "note": "Compares reference designators, pin/pad number sets and per-pin "
                    "net names only. Footprint assignment, pin direction, no-connect flags and "
                    "electrical rules are not checked; unnumbered board pads are skipped.",
                },
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"verify_netlist_consistency error: {exc}")
            return _fail(str(exc))

    def _handle_audit_fab_rules(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            if not board_path.is_file():
                return _fail(f"Board not found: {board_path}")
            return v.audit_fab_rules(
                board_path,
                str(params.get("profile", "jlcpcb_2layer")),
                overrides=params.get("overrides"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"audit_fab_rules error: {exc}")
            return _fail(str(exc))

    def _handle_audit_trace_current(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            if not board_path.is_file():
                return _fail(f"Board not found: {board_path}")
            return v.audit_trace_current(
                board_path,
                params.get("netCurrents"),
                float(params.get("copperOz", 1.0)),
                float(params.get("tempRiseC", 10.0)),
                str(params.get("layerClass", "external")),
                float(params.get("safetyFactor", 1.4)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"audit_trace_current error: {exc}")
            return _fail(str(exc))

    def _handle_verify_bom_coverage(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            bom_path = Path(params["bomPath"])
            if not board_path.is_file():
                return _fail(f"Board not found: {board_path}")
            try:
                return v.verify_bom_coverage(board_path, bom_path)
            except Exception as exc:  # noqa: BLE001 - board parse/schema errors
                return _fail(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"verify_bom_coverage error: {exc}")
            return _fail(str(exc))
