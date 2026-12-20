"""MCP handlers for the quality/manufacturing-safety tools.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``), so
``self`` is the full interface instance: ``self.jlcpcb_parts`` is available
for BOM lookups and ``self._handle_snapshot_project`` for restore safety.
Pure analysis lives in :mod:`commands.quality`; this module only wires
parameters, subprocesses (``kicad-cli``, LTspice) and file safety.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from commands import quality as q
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


def _run_drc_report(board_path: Path) -> Dict[str, Any]:
    """Run kicad-cli DRC and return the full parsed JSON report, or _fail()."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "drc.json"
        result = _run_cli(
            [
                "pcb",
                "drc",
                "--format",
                "json",
                "-o",
                str(report),
                "--severity-all",
                "--exit-code-violations",
                str(board_path),
            ]
        )
        if not report.exists():
            return _fail(
                f"DRC produced no report (cli_returncode={result.get('returncode')}); "
                f"{result.get('stderr', '')[-300:]}"
            )
        try:
            return {
                "success": True,
                "report": json.loads(report.read_text(encoding="utf-8")),
                "cli_returncode": result.get("returncode"),
            }
        except (ValueError, OSError) as exc:
            return _fail(
                f"DRC ran but its JSON report could not be read: {exc}",
                returncode=result.get("returncode"),
                stderr=result.get("stderr"),
            )


def _run_drc(board_path: Path) -> Dict[str, Any]:
    """Run kicad-cli DRC with a JSON report in a temp dir; never writes the board."""
    run = _run_drc_report(board_path)
    if not run.get("success"):
        return run
    data = run["report"]
    counts = {"errors": 0, "warnings": 0}
    violations: List[Dict[str, Any]] = []
    for v in data.get("violations", []):
        severity = str(v.get("severity", "error")).lower()
        counts["errors" if severity == "error" else "warnings"] += 1
        violations.append(v)
    return {
        "success": True,
        "counts": counts,
        "violations": violations[:50],
        "violation_count": len(violations),
        "cli_returncode": run.get("cli_returncode"),
    }


def _run_erc_report(schematic_path: Path) -> Dict[str, Any]:
    """Run kicad-cli ERC and return the full parsed JSON report, or _fail()."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "erc.json"
        result = _run_cli(
            ["sch", "erc", "--format", "json", "--output", str(report), str(schematic_path)]
        )
        if not report.exists() or report.stat().st_size == 0:
            return _fail(
                f"ERC produced no report (cli_returncode={result.get('returncode')}); "
                f"{result.get('stderr', '')[-300:]}"
            )
        try:
            return {
                "success": True,
                "report": json.loads(report.read_text(encoding="utf-8")),
                "cli_returncode": result.get("returncode"),
            }
        except (ValueError, OSError) as exc:
            return _fail(
                f"ERC ran but its JSON report could not be read: {exc}",
                returncode=result.get("returncode"),
                stderr=result.get("stderr"),
            )


def _erc_error_count(report: Dict[str, Any]) -> int:
    return sum(
        1
        for sheet in report.get("sheets", [])
        for v in sheet.get("violations", [])
        if str(v.get("severity", "error")).lower() == "error"
    )


def _drc_counts(board_path: Path) -> Dict[str, Any]:
    run = _run_drc_report(board_path)
    if not run.get("success"):
        return {"ran": False, "error": run.get("message")}
    counts = {"errors": 0, "warnings": 0}
    for v in run["report"].get("violations", []):
        counts["errors" if str(v.get("severity", "error")).lower() == "error" else "warnings"] += 1
    return {"ran": True, "counts": counts}


def _erc_counts(schematic_path: Path) -> Dict[str, Any]:
    run = _run_erc_report(schematic_path)
    if not run.get("success"):
        return {"ran": False, "error": run.get("message")}
    return {"ran": True, "error_count": _erc_error_count(run["report"])}


def _ltspice_executable() -> Optional[str]:
    candidates = []
    if os.environ.get("LTSPICE_PATH"):
        candidates.append(os.environ["LTSPICE_PATH"])
    candidates.append(shutil.which("ltspice") or "")
    if sys.platform == "win32":
        candidates.append(r"C:\Program Files\ADI\LTspice\LTspice.exe")
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


class QualityHandlersMixin:
    # -- snapshot safety ----------------------------------------------------
    def _handle_diff_snapshots(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.diff_snapshot_dirs(Path(params["snapshotA"]), Path(params["snapshotB"]))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"diff_snapshots error: {exc}")
            return _fail(str(exc))

    def _handle_restore_snapshot(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            snapshot = Path(params["snapshotPath"]).resolve()
            project = Path(params["projectPath"]).resolve()
            if snapshot == project or not snapshot.is_dir() or not project.is_dir():
                return _fail("snapshotPath and projectPath must be different existing directories")
            pre_restore = None
            if params.get("preRestoreSnapshot", True):
                pre = (
                    project
                    / "snapshots"
                    / f"{project.name}_pre_restore_{datetime.now():%Y%m%d_%H%M%S}"
                )
                shutil.copytree(project, pre, ignore=shutil.ignore_patterns("snapshots"))
                pre_restore = str(pre)
            restored = []
            for path in sorted(snapshot.rglob("*")):
                if path.is_file() and "snapshots" not in path.relative_to(snapshot).parts:
                    dest = project / path.relative_to(snapshot)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)
                    restored.append(str(dest.relative_to(project)))
            return {
                "success": True,
                "restored_files": restored,
                "pre_restore_snapshot": pre_restore,
                "message": f"Restored {len(restored)} files from {snapshot}",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"restore_snapshot error: {exc}")
            return _fail(str(exc))

    # -- placement / sync / routing evidence --------------------------------
    def _handle_score_placement(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.score_placement(Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_audit_sync(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.audit_sync(Path(params["schematicPath"]), Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_measure_pair_skew(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.measure_pair_skew(
                Path(params["boardPath"]), params.get("netA"), params.get("netB")
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- calculators ---------------------------------------------------------
    def _handle_calculate_trace_width(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.calculate_trace_width(
                float(params["currentA"]),
                float(params["copperOz"]),
                float(params.get("tempRiseC", 20.0)),
                str(params.get("layer", "internal")),
                float(params.get("safetyFactor", 1.0)),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_estimate_impedance(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.estimate_impedance(
                str(params["layerType"]),
                float(params["dielectricHeightMm"]),
                float(params["er"]),
                float(params["widthMm"]),
                float(params.get("copperThicknessMm", 0.035)),
                params.get("gapMm"),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- BOM -----------------------------------------------------------------
    def _handle_audit_bom(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            parsed = q.parse_bom_csv(Path(params["bomPath"]))
            if not parsed.get("success"):
                return parsed
            lookup = None
            parts = getattr(self, "jlcpcb_parts", None)
            if parts is not None and getattr(parts, "conn", None) is not None:
                lookup = parts.get_part_info
            return q.audit_bom_rows(
                parsed["rows"], lookup=lookup, quantity=int(params.get("quantity", 1))
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- manufacturing -------------------------------------------------------
    def _handle_validate_for_manufacturing(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            board = q.parse_sexp(board_path)
            fps = q.board_footprints(board)
            outline = q.board_outline(board)
            issues: List[Dict[str, Any]] = []
            if not outline["found"]:
                issues.append(
                    {
                        "kind": "no_outline",
                        "severity": "error",
                        "detail": "No Edge.Cuts outline (gr_poly/gr_rect) found.",
                    }
                )
            elif outline["kind"] == "gr_poly" and not outline["closed"]:
                issues.append(
                    {
                        "kind": "outline_not_closed",
                        "severity": "warning",
                        "detail": "Edge.Cuts gr_poly first and last points differ.",
                    }
                )
            if not fps:
                issues.append(
                    {
                        "kind": "no_footprints",
                        "severity": "error",
                        "detail": "Board has no footprints.",
                    }
                )
            unplaced = [fp["reference"] for fp in fps if not fp["at"]]
            if unplaced:
                issues.append(
                    {"kind": "unplaced_footprints", "severity": "error", "references": unplaced}
                )
            fiducials = [
                fp["reference"]
                for fp in fps
                if "fiducial" in fp["lib_id"].lower() or "fiducial" in fp["value"].lower()
            ]
            if not fiducials:
                issues.append(
                    {
                        "kind": "no_fiducials",
                        "severity": "warning",
                        "detail": "No footprint whose lib_id/value mentions 'fiducial' "
                        "(heuristic detection; KiCad fiducials are usually a "
                        "footprint named *Fiducial*).",
                    }
                )
            drc = None
            if params.get("runCliDrc", True):
                drc = _run_drc(board_path)
                if drc.get("success"):
                    if drc["counts"]["errors"]:
                        issues.append(
                            {"kind": "drc_errors", "severity": "error", "counts": drc["counts"]}
                        )
                else:
                    issues.append(
                        {
                            "kind": "drc_unavailable",
                            "severity": "warning",
                            "detail": drc.get("message", "kicad-cli DRC did not run"),
                        }
                    )
            errors = [i for i in issues if i["severity"] == "error"]
            verdict = "READY" if not issues else "NOT READY" if errors else "READY_WITH_WARNINGS"
            if drc and not drc.get("success"):
                verdict = "INCOMPLETE"
            return {
                "success": True,
                "verdict": verdict,
                "issues": issues,
                "drc": drc,
                "coverage": {
                    "footprints": len(fps),
                    "zones": q.board_zone_count(board),
                    "outline": outline.get("kind", "none"),
                    "fiducials_found": fiducials,
                    "note": "Checks outline, placement and DRC only. Drill size, "
                    "silkscreen clearance and stackup compatibility are not proven.",
                },
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"validate_for_manufacturing error: {exc}")
            return _fail(str(exc))

    def _handle_export_jlcpcb_package(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            out = Path(params["outputDir"])
            if out.exists() and any(out.iterdir()) and not params.get("force", False):
                return _fail(
                    f"Output directory is not empty: {out} (pass force=true to overwrite into it)"
                )
            out.mkdir(parents=True, exist_ok=True)
            generated: List[Dict[str, Any]] = []
            failed: List[Dict[str, Any]] = []

            def run(name: str, args: List[str]) -> None:
                result = _run_cli(args)
                if result.get("success"):
                    generated.append({"step": name, "args": args})
                else:
                    failed.append(
                        {
                            "step": name,
                            "returncode": result.get("returncode"),
                            "stderr": (result.get("stderr") or "")[-500:],
                        }
                    )

            run("gerbers", ["pcb", "export", "gerbers", "-o", str(out), str(board_path)])
            run(
                "drill",
                [
                    "pcb",
                    "export",
                    "drill",
                    "-o",
                    str(out),
                    "--drill-option",
                    "gerber",
                    "--format",
                    "gerber",
                    str(board_path),
                ],
            )
            run(
                "position",
                [
                    "pcb",
                    "export",
                    "pos",
                    "-o",
                    str(out / "position.csv"),
                    "--units",
                    "mm",
                    str(board_path),
                ],
            )
            schematic = params.get("schematicPath")
            if schematic:
                run(
                    "bom",
                    [
                        "sch",
                        "export",
                        "bom",
                        "-o",
                        str(out / "bom.csv"),
                        "--format-preset",
                        "CSV",
                        "--exclude-dnp",
                        str(schematic),
                    ],
                )
            manifest = []
            for path in sorted(
                p for p in out.rglob("*") if p.is_file() and p.name != "manifest.json"
            ):
                manifest.append(
                    {
                        "file": str(path.relative_to(out)),
                        "bytes": path.stat().st_size,
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                )
            (out / "manifest.json").write_text(
                json.dumps(
                    {
                        "board": str(board_path),
                        "schematic": schematic,
                        "generated": generated,
                        "failed": failed,
                        "files": manifest,
                    },
                    indent=2,
                ),
                encoding="utf-8",
                newline="\n",
            )
            return {
                "success": not failed,
                "output_dir": str(out),
                "complete": not failed and bool(manifest),
                "files": manifest,
                "failed_steps": failed,
                "message": "Package generation never uploads anything; review the manifest "
                "and the JLCPCB order preview before ordering.",
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"export_jlcpcb_package error: {exc}")
            return _fail(str(exc))

    def _handle_check_pin_map(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            fps = q.board_footprints(q.parse_sexp(board_path))
            unconnected = [
                {"reference": fp["reference"], "pad": p["number"]}
                for fp in fps
                for p in fp["pads"]
                if not p["net"]
            ]
            coverage: Dict[str, Any] = {"footprints": len(fps)}
            result: Dict[str, Any] = {
                "success": True,
                "unconnected_pads": unconnected,
                "coverage": coverage,
            }
            schematic = params.get("schematicPath")
            if not schematic:
                result["coverage"]["netlist"] = "skipped (no schematicPath)"
                return result
            cli = resolve_kicad_cli()
            if not cli:
                result["coverage"]["netlist"] = "unavailable (kicad-cli not found)"
                result["verdict"] = "INCOMPLETE"
                return result
            import tempfile

            with tempfile.TemporaryDirectory() as tmp:
                netlist = Path(tmp) / "netlist.net"
                run = _run_cli(
                    [
                        "sch",
                        "export",
                        "netlist",
                        "-o",
                        str(netlist),
                        "--format",
                        "python",
                        str(schematic),
                    ]
                )
                if not run.get("success") or not netlist.exists():
                    result["coverage"]["netlist"] = "export failed"
                    result["verdict"] = "INCOMPLETE"
                    return result
                comps = {}
                for comp in q.top_level(q.parse_sexp(netlist), "comp"):
                    ref = q.atom(comp, "ref", 1)
                    pins = [
                        {"number": q.atom(pin, "num", 1), "net": q.net_name(pin)}
                        for pin in q.children(comp, "pin")
                    ]
                    if ref:
                        comps[str(ref)] = {"footprint": q.atom(comp, "footprint", 1), "pins": pins}
            by_ref = {fp["reference"]: fp for fp in fps}
            mismatches: List[Dict[str, Any]] = []
            for ref, comp in comps.items():
                fp = by_ref.get(ref)
                if fp is None:
                    mismatches.append({"reference": ref, "kind": "no_footprint_on_board"})
                    continue
                board_numbers = {p["number"] for p in fp["pads"]}
                netlist_numbers = {str(pin["number"]) for pin in comp["pins"]}
                if board_numbers != netlist_numbers:
                    mismatches.append(
                        {
                            "reference": ref,
                            "kind": "pad_count_mismatch",
                            "board_only": sorted(board_numbers - netlist_numbers),
                            "netlist_only": sorted(netlist_numbers - board_numbers),
                        }
                    )
            result["pad_mismatches"] = mismatches
            result["coverage"]["netlist"] = "checked"
            result["verdict"] = "issues" if mismatches or unconnected else "ok"
            return result
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- panelization ---------------------------------------------------------
    def _handle_plan_panel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.plan_panel(
                Path(params["boardPath"]),
                int(params["cols"]),
                int(params["rows"]),
                float(params.get("railWidthMm", 5.0)),
                float(params.get("spacingMm", 3.0)),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_generate_panel_pcb(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.generate_panel_pcb(
                Path(params["boardPath"]),
                Path(params["outputPath"]),
                int(params["cols"]),
                int(params["rows"]),
                float(params.get("railWidthMm", 5.0)),
                float(params.get("spacingMm", 3.0)),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- patterns --------------------------------------------------------------
    def _handle_list_patterns(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return q.list_patterns()

    def _handle_get_pattern(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return q.get_pattern(str(params["pattern"]))

    # -- LTspice ----------------------------------------------------------------
    def _handle_check_ltspice(self, params: Dict[str, Any]) -> Dict[str, Any]:
        exe = _ltspice_executable()
        if not exe:
            return {
                "success": False,
                "found": False,
                "message": "LTspice executable not found. Set LTSPICE_PATH or put 'ltspice' "
                "on PATH (this workstation: ~/.local/bin/ltspice, a Wine launcher).",
            }
        return {"success": True, "found": True, "executable": exe}

    def _handle_run_ltspice_headless(self, params: Dict[str, Any]) -> Dict[str, Any]:
        exe = _ltspice_executable()
        if not exe:
            return {
                "success": False,
                "verdict": "INCOMPLETE",
                "message": "LTspice not found; see check_ltspice.",
            }
        circuit = Path(params["circuitPath"])
        if not circuit.is_file():
            return _fail(f"Circuit file not found: {circuit}")
        out_dir = Path(params.get("outputDir") or circuit.parent)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                [exe, "-b", str(circuit)],
                capture_output=True,
                text=True,
                timeout=int(params.get("timeoutS", 300)),
                stdin=subprocess.DEVNULL,
                creationflags=windows_no_console_flags(),
            )
        except subprocess.TimeoutExpired:
            return _fail(f"LTspice timed out after {params.get('timeoutS', 300)}s")
        artifacts = sorted(
            p.name
            for p in out_dir.iterdir()
            if p.is_file() and p.suffix.lower() in (".raw", ".log", ".op", ".plt")
        )
        log_path = out_dir / f"{circuit.stem}.log"
        parsed = q.parse_ltspice_log(log_path) if log_path.exists() else None
        return {
            "success": proc.returncode == 0,
            "returncode": proc.returncode,
            "artifacts": artifacts,
            "log": parsed,
            "stderr": proc.stderr[-1000:],
            "message": "Simulation output is evidence from LTspice, not a guarantee; "
            "check .meas results and errors before trusting them.",
        }

    def _handle_parse_ltspice_raw(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.parse_ltspice_raw(Path(params["rawPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- diagnosis -------------------------------------------------------------
    def _handle_explain_erc(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            schematic = Path(params["schematicPath"])
            if not schematic.is_file():
                return _fail(f"Schematic not found: {schematic}")
            run = _run_erc_report(schematic)
            if not run.get("success"):
                return _fail(
                    run.get("message", "ERC did not run"), cli_returncode=run.get("cli_returncode")
                )
            return q.explain_erc_report(run["report"], limit=int(params.get("limit", 50)))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_explain_drc(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board = Path(params["boardPath"])
            if not board.is_file():
                return _fail(f"Board not found: {board}")
            run = _run_drc_report(board)
            if not run.get("success"):
                return _fail(
                    run.get("message", "DRC did not run"), cli_returncode=run.get("cli_returncode")
                )
            return q.explain_drc_report(run["report"], limit=int(params.get("limit", 50)))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- board audits ------------------------------------------------------------
    def _handle_audit_decoupling(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.audit_decoupling(
                Path(params["boardPath"]), float(params.get("maxDistanceMm", 5.0))
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_audit_testpoints(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.audit_testpoints(Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_audit_silkscreen(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.audit_silkscreen(
                Path(params["boardPath"]), float(params.get("clearanceMm", 0.25))
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_summarize_copper_by_class(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.summarize_copper_by_class(Path(params["boardPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_audit_unrouted(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.audit_unrouted(Path(params["boardPath"]), int(params.get("minPads", 2)))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_plan_pattern_instantiation(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.plan_pattern_instantiation(
                str(params["pattern"]),
                float(params.get("originX", 0.0)),
                float(params.get("originY", 0.0)),
                float(params.get("spacingMm", 10.0)),
                str(params.get("powerNet", "+3V3")),
                str(params.get("groundNet", "GND")),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- delegation: preflight, project profile, apply, context -------------

    def _handle_preflight(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Environment + project readiness for autonomous work. Read-only.

        Required checks (failure blocks mutations): Python/pcbnew import,
        kicad-cli present, no KiCad lock files in the project dir. Optional:
        footprint dir, JLCPCB database, LTspice. An agent should call this
        before a delegation session and stop if the verdict is ``blocked``.
        """
        try:
            checks: Dict[str, Any] = {}
            try:
                proc = subprocess.run(
                    [sys.executable, "-c", "import pcbnew; print(pcbnew.Version())"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    stdin=subprocess.DEVNULL,
                    creationflags=windows_no_console_flags(),
                )
                checks["pcbnew"] = {
                    "ok": proc.returncode == 0,
                    "required": True,
                    "detail": (proc.stdout or proc.stderr).strip()[-200:],
                }
            except (subprocess.TimeoutExpired, OSError) as exc:
                checks["pcbnew"] = {"ok": False, "required": True, "detail": str(exc)}
            cli = _run_cli(["--version"], timeout=30)
            checks["kicad_cli"] = {
                "ok": bool(cli.get("success")),
                "required": True,
                "detail": (cli.get("stdout") or cli.get("stderr") or "").strip()[-200:],
            }
            fp_dir = os.environ.get("KICAD10_FOOTPRINT_DIR") or str(
                Path.home() / ".local/opt/AppDir/share/kicad/footprints"
            )
            checks["footprint_dir"] = {
                "ok": Path(fp_dir).is_dir(),
                "required": False,
                "detail": fp_dir,
            }
            checks["auto_snapshot"] = {
                "ok": os.environ.get("KICAD_MCP_AUTO_SNAPSHOT") == "1",
                "required": False,
                "detail": "KICAD_MCP_AUTO_SNAPSHOT=1 enables pre-mutation checkpoints",
            }
            parts = getattr(self, "jlcpcb_parts", None)
            jlc_ok = parts is not None and getattr(parts, "conn", None) is not None
            checks["jlcpcb_db"] = {
                "ok": jlc_ok,
                "required": False,
                "detail": "JLCPCB database loaded" if jlc_ok else "database not loaded",
            }
            ltspice_ok = _ltspice_executable() is not None
            checks["ltspice"] = {
                "ok": ltspice_ok,
                "required": False,
                "detail": "LTspice executable found" if ltspice_ok else "LTspice not found",
            }
            project_path = (
                params.get("projectPath") or params.get("boardPath") or params.get("schematicPath")
            )
            if project_path:
                directory = Path(project_path)
                if not directory.is_dir():
                    directory = directory.parent
                locks = q.find_lock_files(directory)
                checks["no_lock_files"] = {
                    "ok": not locks,
                    "required": True,
                    "detail": locks or "no *.lck files",
                    "project_dir": str(directory),
                }
            return q.summarize_preflight(checks)
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_get_project_profile(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.load_project_profile(Path(params["projectPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_set_project_profile(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Merge ``update`` into .kicad-mcp/profile.json (sidecar only, never design files)."""
        try:
            project = Path(params["projectPath"])
            if not project.is_dir():
                return _fail(f"Project directory not found: {project}")
            update = params.get("update")
            error = q.validate_profile_update(update or {})
            if error:
                return _fail(error)
            current = q.load_project_profile(project)
            merged = {k: v for k, v in current.items() if k not in ("source", "profile_error")}
            merged.update(update or {})
            target = q.profile_path(project)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(merged, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
            return {"success": True, "profile": merged, "path": str(target)}
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_apply_pattern(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Apply a pattern with a safety loop: snapshot -> place -> ERC -> restore on failure.

        Refuses when KiCad lock files are present (open project). Power/ground
        nets default from the project profile. ERC errors after applying
        restore the pre-apply snapshot instead of leaving a broken schematic.
        """
        try:
            schematic = Path(params["schematicPath"])
            if not schematic.is_file():
                return _fail(f"Schematic not found: {schematic}")
            project_dir = schematic.parent
            locks = q.find_lock_files(project_dir)
            if locks:
                return _fail(f"KiCad lock files present, refusing to edit an open project: {locks}")
            profile = q.load_project_profile(project_dir)
            plan = q.plan_pattern_instantiation(
                str(params["pattern"]),
                float(params.get("originX", 0.0)),
                float(params.get("originY", 0.0)),
                float(params.get("spacingMm", 10.0)),
                str(params.get("powerNet", profile["powerNet"])),
                str(params.get("groundNet", profile["groundNet"])),
            )
            if not plan.get("success"):
                return plan
            restore_on_failure = bool(params.get("restoreOnFailure", True))
            snapshot = None
            if restore_on_failure:
                snap = self._handle_snapshot_project(
                    {"projectPath": str(project_dir), "label": f"apply_pattern_{plan['pattern']}"}
                )
                if not snap.get("success"):
                    return _fail(
                        f"Snapshot failed, aborting before mutation: {snap.get('message')}"
                    )
                snapshot = snap["snapshotPath"]
            result = self.batch_commands.batch_add_and_connect(
                q.apply_pattern_params(plan, str(schematic))
            )
            if result.get("added_count", 0) <= 0:
                restored = None
                if snapshot:
                    restored = self._handle_restore_snapshot(
                        {
                            "snapshotPath": snapshot,
                            "projectPath": str(project_dir),
                            "preRestoreSnapshot": False,
                        }
                    )
                return {
                    **result,
                    "success": False,
                    "snapshot_path": snapshot,
                    "restored": bool(restored and restored.get("success")),
                    "message": f"Pattern {plan['pattern']} placed nothing; "
                    f"restored={bool(restored and restored.get('success'))}",
                }
            verification: Dict[str, Any] = {}
            if bool(params.get("verifyWithErc", True)):
                erc = _run_erc_report(schematic)
                if erc.get("success"):
                    error_count = _erc_error_count(erc["report"])
                    verification = {"erc_error_count": error_count}
                    if error_count and restore_on_failure and snapshot:
                        self._handle_restore_snapshot(
                            {
                                "snapshotPath": snapshot,
                                "projectPath": str(project_dir),
                                "preRestoreSnapshot": False,
                            }
                        )
                        return {
                            "success": False,
                            "pattern": plan["pattern"],
                            "verification": verification,
                            "snapshot_path": snapshot,
                            "restored": True,
                            "message": f"ERC reported {error_count} error(s) after applying "
                            f"{plan['pattern']}; schematic restored from snapshot.",
                        }
                else:
                    verification = {"erc": "unavailable", "detail": erc.get("message")}
            return {
                **result,
                "pattern": plan["pattern"],
                "snapshot_path": snapshot,
                "restored": False,
                "verification": verification,
            }
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_design_context(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """One-call orientation: board/schematic summaries, profile, DRC/ERC counts.

        Read-only. A section that cannot run is reported as not-run, never
        guessed, so an agent knows what it does not know before editing.
        """
        board_path = params.get("boardPath")
        schematic_path = params.get("schematicPath")
        if not board_path and not schematic_path:
            return _fail("boardPath and/or schematicPath is required")
        run_cli = bool(params.get("runCliChecks", True))
        result: Dict[str, Any] = {"success": True, "sections": {}}

        def collect(name: str, fn) -> None:
            try:
                result["sections"][name] = fn()
            except Exception as exc:  # noqa: BLE001
                result["sections"][name] = {"ran": False, "error": str(exc)}

        if board_path:
            if Path(board_path).is_file():
                collect("board", lambda: q.summarize_board_context(Path(board_path)))
                if run_cli:
                    collect("drc_counts", lambda: _drc_counts(Path(board_path)))
            else:
                result["sections"]["board"] = {
                    "ran": False,
                    "error": f"Board not found: {board_path}",
                }
        if schematic_path:
            if Path(schematic_path).is_file():
                collect("schematic", lambda: q.summarize_schematic_context(Path(schematic_path)))
                if run_cli:
                    collect("erc_counts", lambda: _erc_counts(Path(schematic_path)))
            else:
                result["sections"]["schematic"] = {
                    "ran": False,
                    "error": f"Schematic not found: {schematic_path}",
                }
        anchor = schematic_path or board_path
        result["profile"] = q.load_project_profile(Path(anchor).parent)
        return result

    # -- composite review ---------------------------------------------------------
    def _handle_design_review(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Aggregate ERC/DRC/placement/sync/pin-map/power/DFM into one verdict.

        Read-only, file-based. ``mode=fab`` adds manufacturing readiness (and a
        BOM audit when bomPath is given) and applies the stricter placement gate.
        A check that cannot run marks the review INCOMPLETE, never PASS.
        """
        mode = str(params.get("mode", "review"))
        if mode not in ("review", "fab"):
            return _fail("mode must be 'review' or 'fab'")
        board_path = params.get("boardPath")
        schematic_path = params.get("schematicPath")
        if not board_path or not Path(board_path).is_file():
            return _fail(f"Board not found: {board_path}")
        if schematic_path and not Path(schematic_path).is_file():
            return _fail(f"Schematic not found: {schematic_path}")
        run_cli = bool(params.get("runCliChecks", True))
        sections: Dict[str, Any] = {}
        detail: Dict[str, Any] = {}

        def run(name: str, fn) -> Any:
            try:
                result = fn()
            except Exception as exc:  # noqa: BLE001 - one bad section must not hide the rest
                sections[name] = {"ran": False, "error": str(exc)}
                return None
            if isinstance(result, dict) and result.get("success") is False:
                sections[name] = {"ran": False, "error": result.get("message", "check failed")}
                return None
            sections[name] = {"ran": True}
            return result

        if schematic_path and run_cli:

            def _erc():
                run_ = _run_erc_report(Path(schematic_path))
                if not run_.get("success"):
                    raise RuntimeError(run_.get("message", "ERC did not run"))
                return q.explain_erc_report(run_["report"])

            erc = run("erc", _erc)
            if erc:
                sections["erc"].update(
                    errors=erc["counts"].get("error", 0), warnings=erc["counts"].get("warning", 0)
                )
                detail["erc"] = {
                    "counts": erc["counts"],
                    "total_violations": erc["total_violations"],
                    "issues": erc["issues"][:20],
                }
        if run_cli:

            def _drc():
                run_ = _run_drc_report(Path(board_path))
                if not run_.get("success"):
                    raise RuntimeError(run_.get("message", "DRC did not run"))
                return q.explain_drc_report(run_["report"])

            drc = run("drc", _drc)
            if drc:
                sections["drc"].update(
                    errors=drc["counts"].get("error", 0), warnings=drc["counts"].get("warning", 0)
                )
                detail["drc"] = {
                    "counts": drc["counts"],
                    "total_violations": drc["total_violations"],
                    "unconnected_items": drc["unconnected_items"],
                    "issues": drc["issues"][:20],
                }
        placement = run("placement", lambda: q.score_placement(Path(board_path)))
        if placement:
            sections["placement"].update(score=placement["score"], verdict=placement["verdict"])
            detail["placement"] = {
                "score": placement["score"],
                "verdict": placement["verdict"],
                "deductions": placement["deductions"],
            }
        if schematic_path:
            sync = run("sync", lambda: q.audit_sync(Path(schematic_path), Path(board_path)))
            if sync:
                sections["sync"].update(
                    footprint_mismatches=sync["footprint_mismatches"],
                    unplaced_on_board=sync["unplaced_on_board"],
                    only_in_schematic=sync["only_in_schematic"],
                    only_on_board=sync["only_on_board"],
                )
                detail["sync"] = sync
            pin_map = run(
                "pin_map",
                lambda: self._handle_check_pin_map(
                    {"schematicPath": schematic_path, "boardPath": board_path}
                ),
            )
            if pin_map:
                if pin_map.get("verdict") == "INCOMPLETE":
                    sections["pin_map"] = {"ran": False, "error": "netlist could not be produced"}
                else:
                    sections["pin_map"].update(
                        mismatches=pin_map.get("pad_mismatches", []),
                        unconnected_pads=pin_map.get("unconnected_pads", []),
                    )
                detail["pin_map"] = {
                    "verdict": pin_map.get("verdict"),
                    "unconnected_pads": pin_map.get("unconnected_pads", []),
                    "pad_mismatches": pin_map.get("pad_mismatches", []),
                }
        decoupling = run("decoupling", lambda: q.audit_decoupling(Path(board_path)))
        if decoupling:
            sections["decoupling"].update(
                missing=sum(1 for i in decoupling["issues"] if i["kind"] == "missing_decoupling"),
                too_far=sum(1 for i in decoupling["issues"] if i["kind"] == "decoupling_too_far"),
            )
            detail["decoupling"] = decoupling
        testpoints = run("testpoints", lambda: q.audit_testpoints(Path(board_path)))
        if testpoints:
            sections["testpoints"].update(issue_count=len(testpoints["issues"]))
            detail["testpoints"] = testpoints
        silkscreen = run("silkscreen", lambda: q.audit_silkscreen(Path(board_path)))
        if silkscreen:
            sections["silkscreen"].update(issue_count=len(silkscreen["issues"]))
            detail["silkscreen"] = silkscreen
        unrouted = run("unrouted", lambda: q.audit_unrouted(Path(board_path)))
        if unrouted:
            sections["unrouted"].update(issue_count=len(unrouted["issues"]))
            detail["unrouted"] = unrouted
        copper = run("copper", lambda: q.summarize_copper_by_class(Path(board_path)))
        if copper:
            detail["copper"] = copper
        if mode == "fab":
            manufacturing = run(
                "manufacturing",
                lambda: self._handle_validate_for_manufacturing(
                    {"boardPath": board_path, "runCliDrc": False}
                ),
            )
            if manufacturing:
                sections["manufacturing"].update(verdict=manufacturing.get("verdict"))
                detail["manufacturing"] = {
                    "verdict": manufacturing.get("verdict"),
                    "issues": manufacturing.get("issues", []),
                }
            bom_path = params.get("bomPath")
            if bom_path:
                bom = run(
                    "bom",
                    lambda: self._handle_audit_bom(
                        {"bomPath": bom_path, "quantity": int(params.get("quantity", 1))}
                    ),
                )
                if bom:
                    sections["bom"].update(
                        issue_count=len(bom.get("issues", [])),
                        out_of_stock=sum(
                            1 for i in bom.get("issues", []) if i.get("kind") == "out_of_stock"
                        ),
                    )
                    detail["bom"] = bom
        verdict = q.summarize_review(sections, mode=mode)
        return {
            **verdict,
            "board": board_path,
            "schematic": schematic_path,
            "sections": detail,
            "coverage": {
                **verdict.get("coverage", {}),
                "run_cli_checks": run_cli,
                "note": "Sections under 'sections' carry detail; verdict rules are in "
                "summarize_review. INCOMPLETE means a requested check could not run.",
            },
        }
