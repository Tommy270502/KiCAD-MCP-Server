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
        proc = subprocess.run([cli, *args], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL,
                              creationflags=windows_no_console_flags())
    except subprocess.TimeoutExpired:
        return _fail(f"kicad-cli timed out after {timeout}s: {args}")
    except OSError as exc:
        return _fail(f"Failed to run kicad-cli: {exc}")
    return {"success": proc.returncode == 0, "returncode": proc.returncode,
            "stdout": proc.stdout, "stderr": proc.stderr}


def _run_drc(board_path: Path) -> Dict[str, Any]:
    """Run kicad-cli DRC with a JSON report in a temp dir; never writes the board."""
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "drc.json"
        result = _run_cli(["pcb", "drc", "--format", "json", "-o", str(report),
                           "--severity-all", "--exit-code-violations", str(board_path)])
        counts = {"errors": 0, "warnings": 0}
        violations: List[Dict[str, Any]] = []
        if report.exists():
            try:
                data = json.loads(report.read_text(encoding="utf-8"))
                for v in data.get("violations", []):
                    severity = str(v.get("severity", "error")).lower()
                    counts["errors" if severity == "error" else "warnings"] += 1
                    violations.append(v)
            except (ValueError, OSError) as exc:
                return _fail(f"DRC ran but its JSON report could not be read: {exc}",
                             returncode=result.get("returncode"), stderr=result.get("stderr"))
        return {"success": True, "counts": counts, "violations": violations[:50],
                "violation_count": len(violations), "cli_returncode": result.get("returncode")}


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
                pre = project / "snapshots" / f"{project.name}_pre_restore_{datetime.now():%Y%m%d_%H%M%S}"
                shutil.copytree(project, pre, ignore=shutil.ignore_patterns("snapshots"))
                pre_restore = str(pre)
            restored = []
            for path in sorted(snapshot.rglob("*")):
                if path.is_file() and "snapshots" not in path.relative_to(snapshot).parts:
                    dest = project / path.relative_to(snapshot)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, dest)
                    restored.append(str(dest.relative_to(project)))
            return {"success": True, "restored_files": restored,
                    "pre_restore_snapshot": pre_restore,
                    "message": f"Restored {len(restored)} files from {snapshot}"}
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
            return q.measure_pair_skew(Path(params["boardPath"]),
                                       params.get("netA"), params.get("netB"))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- calculators ---------------------------------------------------------
    def _handle_calculate_trace_width(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.calculate_trace_width(float(params["currentA"]), float(params["copperOz"]),
                                           float(params.get("tempRiseC", 20.0)),
                                           str(params.get("layer", "internal")),
                                           float(params.get("safetyFactor", 1.0)))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_estimate_impedance(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.estimate_impedance(str(params["layerType"]),
                                        float(params["dielectricHeightMm"]), float(params["er"]),
                                        float(params["widthMm"]),
                                        float(params.get("copperThicknessMm", 0.035)),
                                        params.get("gapMm"))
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
            return q.audit_bom_rows(parsed["rows"], lookup=lookup,
                                    quantity=int(params.get("quantity", 1)))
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
                issues.append({"kind": "no_outline", "severity": "error",
                               "detail": "No Edge.Cuts outline (gr_poly/gr_rect) found."})
            elif outline["kind"] == "gr_poly" and not outline["closed"]:
                issues.append({"kind": "outline_not_closed", "severity": "warning",
                               "detail": "Edge.Cuts gr_poly first and last points differ."})
            if not fps:
                issues.append({"kind": "no_footprints", "severity": "error",
                               "detail": "Board has no footprints."})
            unplaced = [fp["reference"] for fp in fps if not fp["at"]]
            if unplaced:
                issues.append({"kind": "unplaced_footprints", "severity": "error",
                               "references": unplaced})
            fiducials = [fp["reference"] for fp in fps
                         if "fiducial" in fp["lib_id"].lower() or "fiducial" in fp["value"].lower()]
            if not fiducials:
                issues.append({"kind": "no_fiducials", "severity": "warning",
                               "detail": "No footprint whose lib_id/value mentions 'fiducial' "
                                         "(heuristic detection; KiCad fiducials are usually a "
                                         "footprint named *Fiducial*)."})
            drc = None
            if params.get("runCliDrc", True):
                drc = _run_drc(board_path)
                if drc.get("success"):
                    if drc["counts"]["errors"]:
                        issues.append({"kind": "drc_errors", "severity": "error",
                                       "counts": drc["counts"]})
                else:
                    issues.append({"kind": "drc_unavailable", "severity": "warning",
                                   "detail": drc.get("message", "kicad-cli DRC did not run")})
            errors = [i for i in issues if i["severity"] == "error"]
            verdict = "READY" if not issues else "NOT READY" if errors else "READY_WITH_WARNINGS"
            if drc and not drc.get("success"):
                verdict = "INCOMPLETE"
            return {"success": True, "verdict": verdict, "issues": issues, "drc": drc,
                    "coverage": {"footprints": len(fps), "zones": q.board_zone_count(board),
                                 "outline": outline.get("kind", "none"),
                                 "fiducials_found": fiducials,
                                 "note": "Checks outline, placement and DRC only. Drill size, "
                                         "silkscreen clearance and stackup compatibility are not proven."}}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"validate_for_manufacturing error: {exc}")
            return _fail(str(exc))

    def _handle_export_jlcpcb_package(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            out = Path(params["outputDir"])
            if out.exists() and any(out.iterdir()) and not params.get("force", False):
                return _fail(f"Output directory is not empty: {out} (pass force=true to overwrite into it)")
            out.mkdir(parents=True, exist_ok=True)
            generated: List[Dict[str, Any]] = []
            failed: List[Dict[str, Any]] = []

            def run(name: str, args: List[str]) -> None:
                result = _run_cli(args)
                if result.get("success"):
                    generated.append({"step": name, "args": args})
                else:
                    failed.append({"step": name, "returncode": result.get("returncode"),
                                   "stderr": (result.get("stderr") or "")[-500:]})

            run("gerbers", ["pcb", "export", "gerbers", "-o", str(out), str(board_path)])
            run("drill", ["pcb", "export", "drill", "-o", str(out), "--drill-option", "gerber",
                          "--format", "gerber", str(board_path)])
            run("position", ["pcb", "export", "pos", "-o", str(out / "position.csv"),
                             "--units", "mm", str(board_path)])
            schematic = params.get("schematicPath")
            if schematic:
                run("bom", ["sch", "export", "bom", "-o", str(out / "bom.csv"),
                            "--format-preset", "CSV", "--exclude-dnp", str(schematic)])
            manifest = []
            for path in sorted(p for p in out.rglob("*") if p.is_file() and p.name != "manifest.json"):
                manifest.append({"file": str(path.relative_to(out)), "bytes": path.stat().st_size,
                                 "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            (out / "manifest.json").write_text(json.dumps(
                {"board": str(board_path), "schematic": schematic, "generated": generated,
                 "failed": failed, "files": manifest}, indent=2), encoding="utf-8", newline="\n")
            return {"success": not failed, "output_dir": str(out),
                    "complete": not failed and bool(manifest),
                    "files": manifest, "failed_steps": failed,
                    "message": "Package generation never uploads anything; review the manifest "
                               "and the JLCPCB order preview before ordering."}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"export_jlcpcb_package error: {exc}")
            return _fail(str(exc))

    def _handle_check_pin_map(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            board_path = Path(params["boardPath"])
            fps = q.board_footprints(q.parse_sexp(board_path))
            unconnected = [{"reference": fp["reference"], "pad": p["number"]}
                           for fp in fps for p in fp["pads"] if not p["net"]]
            coverage: Dict[str, Any] = {"footprints": len(fps)}
            result: Dict[str, Any] = {"success": True, "unconnected_pads": unconnected,
                                      "coverage": coverage}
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
                run = _run_cli(["sch", "export", "netlist", "-o", str(netlist), "--format", "python",
                                str(schematic)])
                if not run.get("success") or not netlist.exists():
                    result["coverage"]["netlist"] = "export failed"
                    result["verdict"] = "INCOMPLETE"
                    return result
                comps = {}
                for comp in q.top_level(q.parse_sexp(netlist), "comp"):
                    ref = q.atom(comp, "ref", 1)
                    pins = [{"number": q.atom(pin, "num", 1), "net": q.net_name(pin)}
                            for pin in q.children(comp, "pin")]
                    if ref:
                        comps[str(ref)] = {"footprint": q.atom(comp, "footprint", 1), "pins": pins}
            by_ref = {fp["reference"]: fp for fp in fps}
            mismatches = []
            for ref, comp in comps.items():
                fp = by_ref.get(ref)
                if fp is None:
                    mismatches.append({"reference": ref, "kind": "no_footprint_on_board"})
                    continue
                board_numbers = {p["number"] for p in fp["pads"]}
                netlist_numbers = {str(pin["number"]) for pin in comp["pins"]}
                if board_numbers != netlist_numbers:
                    mismatches.append({"reference": ref, "kind": "pad_count_mismatch",
                                       "board_only": sorted(board_numbers - netlist_numbers),
                                       "netlist_only": sorted(netlist_numbers - board_numbers)})
            result["pad_mismatches"] = mismatches
            result["coverage"]["netlist"] = "checked"
            result["verdict"] = "issues" if mismatches or unconnected else "ok"
            return result
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    # -- panelization ---------------------------------------------------------
    def _handle_plan_panel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.plan_panel(Path(params["boardPath"]), int(params["cols"]), int(params["rows"]),
                                float(params.get("railWidthMm", 5.0)), float(params.get("spacingMm", 3.0)))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))

    def _handle_generate_panel_pcb(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.generate_panel_pcb(Path(params["boardPath"]), Path(params["outputPath"]),
                                        int(params["cols"]), int(params["rows"]),
                                        float(params.get("railWidthMm", 5.0)),
                                        float(params.get("spacingMm", 3.0)))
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
            return {"success": False, "found": False,
                    "message": "LTspice executable not found. Set LTSPICE_PATH or put 'ltspice' "
                               "on PATH (this workstation: ~/.local/bin/ltspice, a Wine launcher)."}
        return {"success": True, "found": True, "executable": exe}

    def _handle_run_ltspice_headless(self, params: Dict[str, Any]) -> Dict[str, Any]:
        exe = _ltspice_executable()
        if not exe:
            return {"success": False, "verdict": "INCOMPLETE", "message": "LTspice not found; see check_ltspice."}
        circuit = Path(params["circuitPath"])
        if not circuit.is_file():
            return _fail(f"Circuit file not found: {circuit}")
        out_dir = Path(params.get("outputDir") or circuit.parent)
        out_dir.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run([exe, "-b", str(circuit)], capture_output=True, text=True,
                                  timeout=int(params.get("timeoutS", 300)), stdin=subprocess.DEVNULL,
                                  creationflags=windows_no_console_flags())
        except subprocess.TimeoutExpired:
            return _fail(f"LTspice timed out after {params.get('timeoutS', 300)}s")
        artifacts = sorted(p.name for p in out_dir.iterdir() if p.is_file()
                           and p.suffix.lower() in (".raw", ".log", ".op", ".plt"))
        log_path = out_dir / f"{circuit.stem}.log"
        parsed = q.parse_ltspice_log(log_path) if log_path.exists() else None
        return {"success": proc.returncode == 0, "returncode": proc.returncode,
                "artifacts": artifacts, "log": parsed,
                "stderr": proc.stderr[-1000:],
                "message": "Simulation output is evidence from LTspice, not a guarantee; "
                           "check .meas results and errors before trusting them."}

    def _handle_parse_ltspice_raw(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return q.parse_ltspice_raw(Path(params["rawPath"]))
        except Exception as exc:  # noqa: BLE001
            return _fail(str(exc))
