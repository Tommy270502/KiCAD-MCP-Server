"""Fabrication and assembly output packaging, verification and drawings.

Pure, file-based helpers used by :mod:`commands.manufacturing_handlers`.
The CLI runner is injected (``run_cli(args) -> {"success", "returncode",
"stdout", "stderr"}``) so the orchestration is testable without kicad-cli.

Safety rules:

* Nothing here uploads anything and nothing modifies a ``.kicad_*`` design
  file.  Export helpers write only inside the explicit ``output_dir``.
* :func:`verify_fab_package` only reads ``package_dir``; it never writes to it.
* Verification is conservative: a verdict is ``INCOMPLETE`` (never ``PASS``)
  when a requested comparison could not run, and ``coverage`` states the
  scope and limits of the evidence.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from commands import quality as q

# A runner accepts the kicad-cli argument vector and returns a dict with at
# least ``success`` (bool); kicad-cli's own ``--version`` / ``--help`` calls are
# routed through the same runner.
CliRunner = Callable[[List[str]], Dict[str, Any]]

GERBER_EXTENSIONS = {
    ".gbr",
    ".gtl",
    ".gbl",
    ".gts",
    ".gbs",
    ".gto",
    ".gbo",
    ".gtp",
    ".gbp",
    ".gta",
    ".gba",
    ".gm1",
    ".gm2",
    ".gm3",
    ".gko",
    ".ger",
    ".pho",
}
DRILL_EXTENSIONS = {".drl", ".xln", ".exc", ".ncd"}
POSITION_EXTENSIONS = {".csv", ".pos", ".cpl", ".txt"}

ASSEMBLY_LAYERS = {
    "top": "F.SilkS,F.Mask,Edge.Cuts,F.Fab,F.CrtYd",
    "bottom": "B.SilkS,B.Mask,Edge.Cuts,B.Fab,B.CrtYd",
}

_FILE_FUNCTION_RE = re.compile(r"(?:%TF\.FileFunction,|#@! TF\.FileFunction,)([^*\n]+)\*")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _rel(path: Path, base: Path) -> str:
    return path.relative_to(base).as_posix()


def _file_record(path: Path, base: Path) -> Dict[str, Any]:
    return {
        "path": _rel(path, base),
        "bytes": path.stat().st_size,
        "sha256": _sha256(path),
    }


def _all_files(base: Path) -> List[Path]:
    return sorted(p for p in base.rglob("*") if p.is_file())


def _output_refusal(output_dir: Path, force: bool) -> Optional[str]:
    if output_dir.exists() and not output_dir.is_dir():
        return f"Output path exists and is not a directory: {output_dir}"
    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        return (
            f"Output directory is not empty: {output_dir} "
            "(pass force=true to write into it anyway)"
        )
    return None


def get_cli_version(run_cli: CliRunner) -> str:
    """Return the kicad-cli version string, or ``"unknown"``."""
    result = run_cli(["--version"])
    text = (result.get("stdout") or "").strip()
    if not text:
        text = (result.get("stderr") or "").strip()
    return text.splitlines()[0].strip() if text else "unknown"


def detect_drill_map_support(run_cli: CliRunner) -> bool:
    """True when the installed kicad-cli accepts --generate-map/--map-format on drill export."""
    result = run_cli(["pcb", "export", "drill", "--help"])
    text = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}"
    return "--generate-map" in text and "--map-format" in text


# ---------------------------------------------------------------------------
# Assembly drawing command builders
# ---------------------------------------------------------------------------


def _assembly_layers(side: str) -> str:
    return ASSEMBLY_LAYERS[side]


def _assembly_export_args(
    board_path: Path, output_file: Path, side: str, fmt: str = "svg"
) -> List[str]:
    if fmt == "pdf":
        args = ["pcb", "export", "pdf", "--mode-single"]
    else:
        args = ["pcb", "export", "svg", "--mode-single", "--exclude-drawing-sheet"]
    if side == "bottom":
        args.append("--mirror")
    args.extend(["--layers", _assembly_layers(side), "-o", str(output_file), str(board_path)])
    return args


def _render_args(board_path: Path, output_file: Path, side: str) -> List[str]:
    return [
        "pcb",
        "render",
        "--side",
        side,
        "--quality",
        "high",
        "-o",
        str(output_file),
        str(board_path),
    ]


def _validate_nonempty_file(path: Path) -> Optional[str]:
    if not path.is_file():
        return f"expected output file was not created: {path.name}"
    if path.stat().st_size == 0:
        return f"output file is empty: {path.name}"
    return None


def _step_result(
    name: str,
    args: List[str],
    required: bool,
    result: Dict[str, Any],
    reason: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    ok = bool(result.get("success")) and reason is None
    step: Dict[str, Any] = {
        "step": name,
        "required": required,
        "optional": not required,
        "success": ok,
        "skipped": False,
        "args": list(args),
        "returncode": result.get("returncode"),
    }
    if reason:
        step["reason"] = reason
    if result.get("stderr"):
        step["stderr"] = str(result.get("stderr"))[-500:]
    step.update(extra)
    return step


def _skipped_step(name: str, required: bool, reason: str) -> Dict[str, Any]:
    return {
        "step": name,
        "required": required,
        "optional": not required,
        "success": True,
        "skipped": True,
        "reason": reason,
        "args": [],
        "returncode": None,
    }


def _failed_entry(step: Dict[str, Any]) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "step": step["step"],
        "required": step.get("required", False),
        "optional": step.get("optional", not step.get("required", False)),
    }
    for key in ("reason", "returncode", "stderr"):
        if step.get(key) is not None:
            entry[key] = step[key]
    return entry


def _snapshot_outputs(base: Path) -> Dict[str, Tuple[int, int]]:
    snap: Dict[str, Tuple[int, int]] = {}
    for p in _all_files(base):
        st = p.stat()
        snap[p.relative_to(base).as_posix()] = (st.st_size, st.st_mtime_ns)
    return snap


def _changed_files(base: Path, before: Dict[str, Tuple[int, int]]) -> List[Path]:
    changed: List[Path] = []
    for p in _all_files(base):
        st = p.stat()
        key = p.relative_to(base).as_posix()
        if before.get(key) != (st.st_size, st.st_mtime_ns):
            changed.append(p)
    return changed


# ---------------------------------------------------------------------------
# export_fab_bundle
# ---------------------------------------------------------------------------


def export_fab_bundle(
    board_path: Path,
    output_dir: Path,
    *,
    schematic_path: Optional[Path] = None,
    include_assembly_drawings: bool = True,
    include_bom: bool = True,
    zip_bundle: bool = True,
    force: bool = False,
    run_cli: CliRunner,
    cli_version: Optional[str] = None,
    drill_map_supported: Optional[bool] = None,
) -> Dict[str, Any]:
    """Generate a fabrication package into ``output_dir``; never uploads.

    Every requested step failing makes ``success`` false.  Steps that are not
    needed for bare PCB fabrication (BOM, assembly drawings, zip) are marked
    ``optional: true`` but a failure in a requested optional step still fails
    the run, so ``complete`` always means "every requested step succeeded".
    """
    board_path = Path(board_path)
    output_dir = Path(output_dir)
    if not board_path.is_file():
        return _fail(f"Board file not found: {board_path}")
    if schematic_path is not None:
        schematic_path = Path(schematic_path)
        if not schematic_path.is_file():
            return _fail(f"Schematic file not found: {schematic_path}")
    refusal = _output_refusal(output_dir, force)
    if refusal:
        return _fail(refusal)

    if cli_version is None:
        cli_version = get_cli_version(run_cli)
    if drill_map_supported is None:
        drill_map_supported = detect_drill_map_support(run_cli)

    output_dir.mkdir(parents=True, exist_ok=True)
    steps: List[Dict[str, Any]] = []

    def run_dir_step(name: str, args: List[str], required: bool) -> None:
        before = _snapshot_outputs(output_dir)
        result = run_cli(args)
        reason = None
        if result.get("success"):
            if not _changed_files(output_dir, before):
                reason = "kicad-cli reported success but produced no new or changed files"
        step = _step_result(name, args, required, result, reason=reason)
        steps.append(step)

    def run_file_step(name: str, args: List[str], target: Path, required: bool) -> None:
        result = run_cli(args)
        reason = None
        if result.get("success"):
            reason = _validate_nonempty_file(target)
        step = _step_result(name, args, required, result, reason=reason, output=_rel(target, output_dir))
        steps.append(step)

    # --- required: Gerbers (kicad-cli default is X2; --no-x2 is not passed) ---
    gerber_args = ["pcb", "export", "gerbers", "-o", str(output_dir), str(board_path)]
    run_dir_step("gerbers", gerber_args, True)

    # --- required: drill, Gerber format, map only if the CLI supports it ---
    drill_args = ["pcb", "export", "drill", "--format", "gerber", "-o", str(output_dir)]
    drill_map_passed = False
    if drill_map_supported:
        drill_args.extend(["--generate-map", "--map-format", "gerberx2"])
        drill_map_passed = True
    drill_args.append(str(board_path))
    run_dir_step("drill", drill_args, True)

    # --- required: position / CPL, mm, both sides ---
    position_path = output_dir / "position.csv"
    position_args = [
        "pcb",
        "export",
        "pos",
        "--format",
        "csv",
        "--units",
        "mm",
        "--side",
        "both",
        "-o",
        str(position_path),
        str(board_path),
    ]
    run_file_step("position", position_args, position_path, True)

    # --- optional: BOM CSV from the schematic ---
    bom_path = output_dir / "bom.csv"
    if not include_bom:
        steps.append(_skipped_step("bom", False, "includeBom=false"))
    elif schematic_path is None:
        steps.append(_skipped_step("bom", False, "no schematicPath supplied"))
    else:
        bom_args = [
            "sch",
            "export",
            "bom",
            "-o",
            str(bom_path),
            "--format-preset",
            "CSV",
            "--exclude-dnp",
            str(schematic_path),
        ]
        run_file_step("bom", bom_args, bom_path, False)

    # --- optional: assembly drawings (3D render, SVG fallback if render fails) ---
    if not include_assembly_drawings:
        steps.append(_skipped_step("assembly_drawings", False, "includeAssemblyDrawings=false"))
    else:
        for side in ("top", "bottom"):
            png_path = output_dir / f"assembly_{side}.png"
            render_args = _render_args(board_path, png_path, side)
            render_result = run_cli(render_args)
            render_reason = None
            if render_result.get("success"):
                render_reason = _validate_nonempty_file(png_path)
            if render_result.get("success") and render_reason is None:
                steps.append(
                    _step_result(
                        f"assembly_{side}",
                        render_args,
                        False,
                        render_result,
                        output=_rel(png_path, output_dir),
                    )
                )
                continue
            # Render unavailable or unusable: fall back to an SVG layer plot.
            if png_path.exists():
                try:
                    png_path.unlink()
                except OSError:
                    pass
            svg_path = output_dir / f"assembly_{side}.svg"
            svg_args = _assembly_export_args(board_path, svg_path, side, "svg")
            svg_result = run_cli(svg_args)
            svg_reason = None
            if svg_result.get("success"):
                svg_reason = _validate_nonempty_file(svg_path)
            step = _step_result(
                f"assembly_{side}",
                svg_args,
                False,
                svg_result,
                reason=svg_reason,
                output=_rel(svg_path, output_dir),
                method="svg_fallback",
                render_attempt={
                    "args": render_args,
                    "returncode": render_result.get("returncode"),
                    "reason": render_reason
                    or (str(render_result.get("stderr") or "")[-300:] or "render failed"),
                },
            )
            steps.append(step)

    failed_steps = [_failed_entry(s) for s in steps if not s["success"]]
    success = not failed_steps

    # --- manifest + notes (reserved names are excluded from the manifest) ---
    manifest_path = output_dir / "manifest.json"
    zip_path = output_dir / "fab_bundle.zip"
    reserved = {"manifest.json", "fab_bundle.zip"}
    generated_files = [
        _file_record(p, output_dir)
        for p in _all_files(output_dir)
        if _rel(p, output_dir) not in reserved
    ]
    notes_path = output_dir / "fab_notes.txt"
    step_lines = []
    for s in steps:
        state = "skipped" if s.get("skipped") else ("ok" if s["success"] else "FAILED")
        detail = f" ({s['reason']})" if s.get("reason") else ""
        step_lines.append(f"- {s['step']}: {state}{detail}")
    notes_lines = [
        "Fabrication bundle notes",
        f"Generated: {_now_iso()}",
        f"Board: {board_path}",
        f"Schematic: {schematic_path if schematic_path is not None else '(none)'}",
        f"kicad-cli: {cli_version}",
        "Gerbers: kicad-cli default Gerber X2 attributes (--no-x2 not passed)",
        "Drill: --format gerber"
        + (
            " with --generate-map --map-format gerberx2"
            if drill_map_passed
            else " (drill map flags not supported by this kicad-cli; not passed)"
        ),
        "Position: --format csv --units mm --side both",
        "Steps:",
        *step_lines,
        "Files:",
        *[
            f"- {rec['path']} ({rec['bytes']} bytes, sha256 {rec['sha256']})"
            for rec in generated_files
        ],
        "",
        "IMPORTANT: Nothing was uploaded anywhere by this tool. Review every "
        "generated file, the board and schematic sources, and the manufacturer's "
        "order preview before ordering.",
        "",
    ]
    notes_path.write_text("\n".join(notes_lines), encoding="utf-8", newline="\n")

    # Recompute after writing the notes so fab_notes.txt is listed in the manifest.
    generated_files = [
        _file_record(p, output_dir)
        for p in _all_files(output_dir)
        if _rel(p, output_dir) not in reserved
    ]
    manifest = {
        "generated_at": _now_iso(),
        "board": {"path": str(board_path), "sha256": _sha256(board_path)},
        "schematic": (
            {"path": str(schematic_path), "sha256": _sha256(schematic_path)}
            if schematic_path is not None
            else None
        ),
        "kicad_cli_version": cli_version,
        "gerber_format": "X2 (kicad-cli default; --no-x2 not passed)",
        "drill_map": drill_map_passed,
        "steps": steps,
        "failed_steps": failed_steps,
        "files": generated_files,
        "note": "Nothing was uploaded. Review this manifest and all files before ordering.",
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    zip_info: Optional[Dict[str, Any]] = None
    if zip_bundle:
        try:
            zip_entries = [
                p for p in _all_files(output_dir) if p.name != "fab_bundle.zip"
            ]
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for p in zip_entries:
                    zf.write(p, _rel(p, output_dir))
            zip_info = {
                "path": str(zip_path),
                "bytes": zip_path.stat().st_size,
                "sha256": _sha256(zip_path),
                "entries": [_rel(p, output_dir) for p in zip_entries],
            }
        except OSError as exc:
            failed_steps.append(
                {
                    "step": "zip",
                    "required": False,
                    "optional": True,
                    "reason": f"could not create {zip_path.name}: {exc}",
                }
            )
            success = False
            # Keep the manifest accurate about the failed zip step.
            manifest["failed_steps"] = failed_steps
            manifest_path.write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
            )

    if success:
        message = (
            "Fabrication bundle generated in "
            f"{output_dir}; nothing was uploaded. Review the manifest and files before ordering."
        )
    else:
        names = ", ".join(f["step"] for f in failed_steps)
        message = (
            f"Fabrication bundle incomplete in {output_dir}: failed step(s): {names}. "
            "Nothing was uploaded."
        )

    result: Dict[str, Any] = {
        "success": success,
        "complete": success,
        "outputDir": str(output_dir),
        "files": generated_files,
        "steps": steps,
        "failed_steps": failed_steps,
        "manifestPath": str(manifest_path),
        "cli_version": cli_version,
        "message": message,
    }
    if zip_info is not None:
        result["zip"] = zip_info
    return result


# ---------------------------------------------------------------------------
# export_assembly_drawings
# ---------------------------------------------------------------------------


def export_assembly_drawings(
    board_path: Path,
    output_dir: Path,
    *,
    sides: Optional[Sequence[str]] = None,
    fmt: str = "svg",
    force: bool = False,
    run_cli: CliRunner,
    cli_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Export per-side assembly layer drawings (SVG or PDF) using kicad-cli."""
    board_path = Path(board_path)
    output_dir = Path(output_dir)
    if not board_path.is_file():
        return _fail(f"Board file not found: {board_path}")
    fmt = (fmt or "svg").lower()
    if fmt not in ("svg", "pdf"):
        return _fail(f"Unsupported format '{fmt}'; use 'svg' or 'pdf'")
    requested = list(sides) if sides is not None else ["top", "bottom"]
    clean_sides: List[str] = []
    for side in requested:
        side_n = str(side).lower()
        if side_n not in ("top", "bottom"):
            return _fail(f"Unsupported side '{side}'; use 'top' and/or 'bottom'")
        if side_n not in clean_sides:
            clean_sides.append(side_n)
    if not clean_sides:
        return _fail("sides must contain at least one of 'top' or 'bottom'")
    refusal = _output_refusal(output_dir, force)
    if refusal:
        return _fail(refusal)

    if cli_version is None:
        cli_version = get_cli_version(run_cli)
    output_dir.mkdir(parents=True, exist_ok=True)

    files: List[Dict[str, Any]] = []
    commands: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    for side in clean_sides:
        out_file = output_dir / f"assembly_{side}.{fmt}"
        args = _assembly_export_args(board_path, out_file, side, fmt)
        result = run_cli(args)
        reason = None
        if result.get("success"):
            reason = _validate_nonempty_file(out_file)
        ok = bool(result.get("success")) and reason is None
        commands.append(
            {
                "side": side,
                "args": args,
                "success": ok,
                "returncode": result.get("returncode"),
            }
        )
        if ok:
            rec = _file_record(out_file, output_dir)
            rec["side"] = side
            files.append(rec)
        else:
            entry: Dict[str, Any] = {
                "side": side,
                "args": args,
                "returncode": result.get("returncode"),
            }
            if reason:
                entry["reason"] = reason
            if result.get("stderr"):
                entry["stderr"] = str(result.get("stderr"))[-500:]
            failed.append(entry)

    success = not failed
    return {
        "success": success,
        "outputDir": str(output_dir),
        "sides": clean_sides,
        "format": fmt,
        "files": files,
        "commands": commands,
        "failed": failed,
        "failed_steps": [f["side"] for f in failed],
        "cli_version": cli_version,
        "coverage": {
            "scope": f"{fmt.upper()} layer plots of the board for sides: {', '.join(clean_sides)}",
            "layers": {side: _assembly_layers(side) for side in clean_sides},
            "mirror_bottom": "bottom" in clean_sides,
            "note": "Visual assembly aid generated from the board by kicad-cli, "
            "not a BOM-driven assembly drawing with CPL callouts. Text mirroring "
            "for the bottom side is handled by KiCad; verify legibility before "
            "sending to an assembler.",
        },
        "message": (
            f"Assembly drawings written to {output_dir}"
            if success
            else f"Assembly drawing export failed for side(s): {', '.join(f['side'] for f in failed)}"
        ),
    }


# ---------------------------------------------------------------------------
# verify_fab_package
# ---------------------------------------------------------------------------


def _classify_file(path: Path, base: Path) -> Dict[str, Any]:
    rel = _rel(path, base)
    name = path.name
    low = name.lower()
    suffix = path.suffix.lower()
    size = path.stat().st_size
    try:
        raw = path.read_bytes()[:16384]
    except OSError:
        raw = b""
    header = raw.decode("utf-8", errors="replace")
    first_line = header.splitlines()[0] if header else ""

    info: Dict[str, Any] = {
        "path": rel,
        "bytes": size,
        "class": "other",
        "side": None,
        "file_function": None,
        "format": "other",
    }
    if name == "manifest.json" and path.parent == base:
        info["class"] = "manifest"
        info["format"] = "json"
        return info
    if suffix == ".zip":
        info["class"] = "archive"
        return info
    if suffix == ".gbrjob":
        info["class"] = "gerber_job"
        info["format"] = "json"
        return info

    def is_position_file() -> bool:
        low_first = first_line.lower()
        if "posx" in low_first and ("ref" in low_first or "designator" in low_first):
            return True
        if "designator" in low_first and ("mid x" in low_first or "center-x" in low_first):
            return True
        if suffix in POSITION_EXTENSIONS and any(
            tok in low for tok in ("position", "_pos", "-pos", "pos.", "cpl", "placement", "centroid")
        ):
            return True
        return False

    if is_position_file():
        info["class"] = "position"
        info["format"] = "csv"
        return info

    file_function: Optional[str] = None
    m = _FILE_FUNCTION_RE.search(header[:4096])
    if m:
        file_function = m.group(1).strip()
        info["file_function"] = file_function

    looks_gerber = bool(file_function) or suffix in GERBER_EXTENSIONS
    if not looks_gerber and ("%FS" in header[:4096] and "%MO" in header[:4096]):
        looks_gerber = True

    if not looks_gerber:
        # Excellon / plain drill files and unknown files.
        if suffix in DRILL_EXTENSIONS or any(
            tok in low for tok in ("drill", "-drl", "_drl", "pth", "npth")
        ):
            info["class"] = "drill"
            info["format"] = "excellon"
        return info

    info["format"] = "gerber"
    ff = (file_function or "").lower()

    def side_from(text: str) -> Optional[str]:
        if "top" in text or "front" in text:
            return "top"
        if "bot" in text or "bottom" in text:
            return "bottom"
        return None

    if ff:
        if "drillmap" in ff or "drill_map" in ff:
            info["class"] = "drill_map"
        elif "drill" in ff:
            info["class"] = "drill"
            info["side"] = side_from(ff)
        elif "copper" in ff:
            info["class"] = "copper"
            info["side"] = side_from(ff)
        elif "soldermask" in ff or "mask" in ff:
            info["class"] = "mask"
            info["side"] = side_from(ff)
        elif "legend" in ff or "silk" in ff:
            info["class"] = "silk"
            info["side"] = side_from(ff)
        elif "profile" in ff or "edge" in ff:
            info["class"] = "edge"
        elif "paste" in ff:
            info["class"] = "paste"
            info["side"] = side_from(ff)
        else:
            info["class"] = "other_gerber"
            info["side"] = side_from(ff)
        return info

    # No X2 FileFunction attribute: fall back to filename tokens.
    if "map" in low and ("drl" in low or "drill" in low):
        info["class"] = "drill_map"
    elif suffix in DRILL_EXTENSIONS or any(tok in low for tok in ("drl", "drill", "pth", "npth")):
        info["class"] = "drill"
        info["side"] = side_from(low)
    elif suffix in (".gtl", ".gbl") or any(tok in low for tok in ("_cu", "copper")):
        info["class"] = "copper"
        if suffix == ".gtl" or "f_cu" in low or "top" in low:
            info["side"] = "top"
        elif suffix == ".gbl" or "b_cu" in low or "bot" in low:
            info["side"] = "bottom"
    elif suffix in (".gts", ".gbs") or "mask" in low:
        info["class"] = "mask"
        if suffix == ".gts" or "f_mask" in low or "top" in low:
            info["side"] = "top"
        elif suffix == ".gbs" or "b_mask" in low or "bot" in low:
            info["side"] = "bottom"
    elif suffix in (".gto", ".gbo") or "silk" in low or "legend" in low:
        info["class"] = "silk"
        if suffix == ".gto" or "f_silk" in low or "top" in low:
            info["side"] = "top"
        elif suffix == ".gbo" or "b_silk" in low or "bot" in low:
            info["side"] = "bottom"
    elif suffix in (".gm1", ".gm2", ".gm3", ".gko") or "edge" in low:
        info["class"] = "edge"
    elif suffix in (".gtp", ".gbp") or "paste" in low:
        info["class"] = "paste"
    else:
        info["class"] = "other_gerber"
    return info


# The board's own flags for a footprint nobody places.
_LEFT_OUT = {"dnp", "exclude_from_bom", "exclude_from_pos_files"}


def _expected_board_info(board_path: Path) -> Tuple[List[str], List[str], set, set]:
    """Copper layers, references, the references left out on purpose, and the
    kinds of holes ("pth", "npth") of a board file."""
    board = q.parse_sexp(board_path)
    layers: List[str] = []
    layers_node = q.child(board, "layers")
    if isinstance(layers_node, list):
        for entry in layers_node[1:]:
            if isinstance(entry, list) and len(entry) >= 2 and isinstance(entry[1], str):
                if entry[1].endswith(".Cu") and entry[1] not in layers:
                    layers.append(entry[1])
    if not layers:
        setup = q.child(board, "setup")
        stackup = q.child(setup, "stackup") if isinstance(setup, list) else None
        if isinstance(stackup, list):
            for item in q.children(stackup, "layer"):
                if len(item) >= 2 and isinstance(item[1], str) and item[1].endswith(".Cu"):
                    if item[1] not in layers:
                        layers.append(item[1])
    footprints = q.board_footprints(board)
    refs = sorted({fp["reference"] for fp in footprints if fp.get("reference")})
    left_out = {fp["reference"] for fp in footprints if _LEFT_OUT & set(fp["attributes"])}
    pads = {pad["type"] for fp in footprints for pad in fp["pads"]}
    holes = {"npth"} if "np_thru_hole" in pads else set()
    if "thru_hole" in pads or q.top_level(board, "via"):
        holes.add("pth")
    return layers, refs, left_out, holes


def _parse_position_refs(path: Path) -> Dict[str, Any]:
    """Parse a position/CPL CSV; returns {refs, ref_column, rows} or raises."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.reader(text.splitlines())
    rows = list(reader)
    if not rows:
        raise ValueError("empty position file")
    header = [h.strip() for h in rows[0]]
    ref_col = None
    for i, col in enumerate(header):
        if col.lower() in ("ref", "designator", "reference", "refs", "refdes"):
            ref_col = i
            break
    if ref_col is None:
        raise ValueError(f"no reference column in header: {header[:8]}")
    refs: List[str] = []
    for row in rows[1:]:
        if len(row) <= ref_col:
            continue
        ref = row[ref_col].strip()
        if ref:
            refs.append(ref)
    return {"refs": refs, "ref_column": header[ref_col], "rows": max(0, len(rows) - 1)}


def _sanity_check_file(
    path: Path, info: Dict[str, Any], board_holes: Optional[set] = None
) -> List[Dict[str, Any]]:
    """Return issue dicts for a single Gerber or drill file."""
    issues: List[Dict[str, Any]] = []
    rel = info["path"]
    cls = info["class"]
    fmt = info["format"]
    size = info["bytes"]
    if cls in ("position", "manifest", "archive", "gerber_job", "other"):
        return issues
    try:
        raw = path.read_bytes()[:16384]
    except OSError as exc:
        return [
            {
                "severity": "error",
                "code": "file_unreadable",
                "file": rel,
                "message": f"Could not read {rel}: {exc}",
            }
        ]
    header = raw.decode("utf-8", errors="replace")

    if fmt == "gerber":
        if size <= 50:
            issues.append(
                {
                    "severity": "error",
                    "code": "gerber_too_small",
                    "file": rel,
                    "message": f"Gerber file {rel} is only {size} bytes (expected > 50)",
                }
            )
        if "%FS" not in header:
            issues.append(
                {
                    "severity": "error",
                    "code": "gerber_missing_format_spec",
                    "file": rel,
                    "message": f"Gerber file {rel} has no %FS format specification",
                }
            )
        if "%MO" not in header:
            issues.append(
                {
                    "severity": "error",
                    "code": "gerber_missing_units",
                    "file": rel,
                    "message": f"Gerber file {rel} has no %MO unit attribute",
                }
            )
        return issues

    if cls == "drill" and fmt == "excellon":
        if size == 0:
            issues.append(
                {
                    "severity": "error",
                    "code": "drill_empty",
                    "file": rel,
                    "message": f"Drill file {rel} is empty",
                }
            )
            return issues
        text = raw.decode("utf-8", errors="replace")
        has_tool = bool(re.search(r"(?m)^T\d+", text))
        has_coord = bool(re.search(r"(?m)^X[-+]?\d+(?:\.\d+)?Y[-+]?\d+(?:\.\d+)?", text))
        if not has_tool and not has_coord and text.rstrip().endswith("M30"):
            # Complete but empty: KiCad writes the plated and the non-plated
            # file even when the board has no such holes.
            kinds = {k for k in ("npth", "pth") if path.stem.lower().endswith(k)}
            kinds = {"npth"} if "npth" in kinds else kinds or {"pth", "npth"}
            if board_holes is None:
                return [
                    {
                        "severity": "warning",
                        "code": "drill_without_holes",
                        "file": rel,
                        "message": f"Drill file {rel} has no holes; right only if the board has "
                        "none of this kind (pass boardPath to check)",
                    }
                ]
            if not kinds & board_holes:
                return issues
        if not has_tool:
            issues.append(
                {
                    "severity": "error",
                    "code": "drill_missing_tools",
                    "file": rel,
                    "message": f"Drill file {rel} has no tool definitions (lines starting T<n>)",
                }
            )
        if not has_coord:
            issues.append(
                {
                    "severity": "error",
                    "code": "drill_missing_coordinates",
                    "file": rel,
                    "message": f"Drill file {rel} has no X/Y coordinate lines",
                }
            )
        return issues
    return issues


def _exported_from(manifest: Dict[str, Any], source: str, path: Path) -> str:
    """Whether the package was made from the board or schematic as it is now."""
    recorded = manifest.get(source)
    sha = recorded.get("sha256") if isinstance(recorded, dict) else None
    if not isinstance(sha, str) or not path.is_file():
        return "not recorded"
    return "this version" if sha.strip().lower() == _sha256(path).lower() else "another version"


def verify_fab_package(
    package_dir: Path,
    *,
    board_path: Optional[Path] = None,
    schematic_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only verification of a fabrication package directory."""
    package_dir = Path(package_dir)
    coverage: Dict[str, Any] = {
        "scope": "Read-only static checks of package files: required file classes, "
        "Gerber/Excellon header sanity, manifest hashes and (with boardPath) "
        "copper-layer count, position-file reference comparison and whether the design "
        "changed after the export.",
        "limits": "Does not run DRC/ERC, does not validate Gerber geometry, "
        "apertures, drill sizes or fabrication-house rules, and does not compare "
        "the BOM against the schematic.",
    }
    if not package_dir.is_dir():
        return _fail(f"Package directory not found: {package_dir}", coverage=coverage)

    issues: List[Dict[str, Any]] = []
    incomplete: List[str] = []

    def add_issue(severity: str, code: str, message: str, **extra: Any) -> None:
        entry: Dict[str, Any] = {"severity": severity, "code": code, "message": message}
        entry.update(extra)
        issues.append(entry)

    all_files = _all_files(package_dir)
    classified = [_classify_file(p, package_dir) for p in all_files]
    by_class: Dict[str, List[Dict[str, Any]]] = {}
    for info in classified:
        by_class.setdefault(info["class"], []).append(info)

    # --- required / expected classes -------------------------------------
    expected_layers: Optional[List[str]] = None
    board_refs: Optional[List[str]] = None
    board_holes: Optional[set] = None
    left_out: set = set()
    if board_path is not None:
        board_path = Path(board_path)
        try:
            expected_layers, board_refs, left_out, board_holes = _expected_board_info(board_path)
            coverage["board"] = {
                "path": str(board_path),
                "copper_layers": expected_layers,
                "footprints": len(board_refs),
                "sha256": _sha256(board_path),
            }
        except Exception as exc:  # noqa: BLE001
            incomplete.append(f"boardPath could not be read ({exc}); layer/ref comparison skipped")
            add_issue(
                "warning",
                "board_unreadable",
                f"Could not parse boardPath {board_path}: {exc}; copper-layer and "
                "position-reference comparisons were not run.",
                file=str(board_path),
            )

    for info in classified:
        issues.extend(_sanity_check_file(package_dir / info["path"], info, board_holes))

    copper = by_class.get("copper", [])
    edge = by_class.get("edge", [])
    drill = by_class.get("drill", [])
    mask = by_class.get("mask", [])
    silk = by_class.get("silk", [])
    position = by_class.get("position", [])

    if expected_layers:
        missing_layers: List[str] = []
        copper_paths = [c["path"].lower().replace(".", "_") for c in copper]
        for layer in expected_layers:
            token = layer.replace(".", "_").lower()
            if layer == "F.Cu":
                present = any(c.get("side") == "top" for c in copper) or any(
                    token in p for p in copper_paths
                )
            elif layer == "B.Cu":
                present = any(c.get("side") == "bottom" for c in copper) or any(
                    token in p for p in copper_paths
                )
            else:
                present = any(token in p for p in copper_paths)
                if not present and not any("_in" in p and "_cu" in p for p in copper_paths):
                    present = len(copper) >= len(expected_layers)
            if not present:
                missing_layers.append(layer)
        if missing_layers:
            add_issue(
                "error",
                "missing_copper_layers",
                f"Missing copper Gerber layer(s) {missing_layers}; board expects "
                f"{expected_layers}.",
            )
        elif len(copper) < len(expected_layers):
            add_issue(
                "error",
                "copper_layer_count",
                f"Found {len(copper)} copper Gerber file(s); board expects "
                f"{len(expected_layers)} ({expected_layers}).",
            )
    elif not copper:
        add_issue(
            "error",
            "missing_copper",
            "No copper Gerber layer found in the package.",
        )
    if not edge:
        add_issue("error", "missing_edge_cuts", "No board outline / Edge.Cuts Gerber found.")
    if not drill:
        add_issue("error", "missing_drill", "No drill file (Gerber or Excellon) found.")
    if not mask:
        add_issue(
            "warning",
            "missing_mask",
            "No solder-mask Gerber found; review whether the board needs mask layers.",
        )
    if not silk:
        add_issue(
            "warning",
            "missing_silkscreen",
            "No silkscreen/legend Gerber found; review assembly markings.",
        )
    if not position:
        add_issue(
            "warning",
            "missing_position",
            "No position/CPL file found; required for automated assembly review.",
        )

    # --- manifest verification -------------------------------------------
    manifest_path = package_dir / "manifest.json"
    manifest_state = "missing"
    if manifest_path.is_file():
        manifest_state = "verified"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("manifest root is not an object")
            entries = manifest.get("files")
            if not isinstance(entries, list):
                raise ValueError("manifest has no 'files' list")
        except (OSError, ValueError) as exc:
            manifest_state = "invalid"
            add_issue(
                "error",
                "manifest_invalid",
                f"manifest.json could not be parsed: {exc}",
                file="manifest.json",
            )
            entries = None
        if entries is not None:
            listed: set = set()
            base_resolved = package_dir.resolve()
            for entry in entries:
                if not isinstance(entry, dict):
                    add_issue(
                        "error",
                        "manifest_entry_invalid",
                        "manifest.json contains a non-object file entry.",
                        file="manifest.json",
                    )
                    continue
                rel = entry.get("path") or entry.get("file")
                sha = entry.get("sha256")
                if not isinstance(rel, str) or not rel or not isinstance(sha, str):
                    add_issue(
                        "error",
                        "manifest_entry_invalid",
                        "manifest.json file entry is missing 'path' or 'sha256'.",
                        file="manifest.json",
                    )
                    continue
                rel_posix = Path(rel).as_posix()
                listed.add(rel_posix)
                target = (package_dir / rel).resolve()
                try:
                    target.relative_to(base_resolved)
                except ValueError:
                    add_issue(
                        "error",
                        "manifest_path_escape",
                        f"manifest.json lists a path outside the package: {rel}",
                        file="manifest.json",
                    )
                    continue
                if not target.is_file():
                    add_issue(
                        "error",
                        "manifest_missing_file",
                        f"manifest.json lists {rel} but the file is missing.",
                        file=rel,
                    )
                    continue
                actual_sha = _sha256(target)
                if actual_sha.lower() != sha.strip().lower():
                    add_issue(
                        "error",
                        "manifest_hash_mismatch",
                        f"SHA-256 mismatch for {rel}: manifest {sha}, actual {actual_sha}.",
                        file=rel,
                    )
            actual_rel = {info["path"] for info in classified}
            ignore_unlisted = {"manifest.json"} | {
                p for p in actual_rel if p.lower().endswith(".zip")
            }
            unlisted = sorted(actual_rel - listed - ignore_unlisted)
            if unlisted:
                add_issue(
                    "warning",
                    "unlisted_files",
                    f"{len(unlisted)} file(s) in the package are not listed in manifest.json: "
                    f"{unlisted[:20]}",
                    files=unlisted[:20],
                )
            exported_from = coverage["exported_from"] = {}
            for source, given in (("board", board_path), ("schematic", schematic_path)):
                if given is None:
                    continue
                exported_from[source] = _exported_from(manifest, source, Path(given))
                if exported_from[source] == "another version":
                    add_issue(
                        "warning",
                        f"{source}_changed_since_export",
                        f"The {source} file changed after this package was exported, so the package "
                        "may show an older design. Export it again before ordering.",
                        file=str(given),
                    )
        coverage["manifest"] = manifest_state
    else:
        coverage["manifest"] = "missing"
        add_issue(
            "warning",
            "manifest_missing",
            "No manifest.json found; file integrity could not be verified.",
        )

    # --- position reference comparison -----------------------------------
    ref_compare: Dict[str, Any] = {"status": "skipped", "reason": "no boardPath supplied"}
    if board_refs is not None:
        if not position:
            ref_compare = {
                "status": "not_run",
                "reason": "no position/CPL file in the package",
            }
            incomplete.append("position reference comparison skipped: no position/CPL file")
        else:
            pos_info = position[0]
            try:
                parsed = _parse_position_refs(package_dir / pos_info["path"])
                pos_refs = parsed["refs"]
                board_set = set(board_refs)
                pos_set = set(pos_refs)
                missing = sorted(board_set - pos_set - left_out)
                extra = sorted(pos_set - board_set)
                ref_compare = {
                    "status": "ran",
                    "file": pos_info["path"],
                    "ref_column": parsed["ref_column"],
                    "rows": parsed["rows"],
                    "board_refs": len(board_set),
                    "position_refs": len(pos_set),
                    "missing": missing[:20],
                    "missing_count": len(missing),
                    "extra": extra[:20],
                    "extra_count": len(extra),
                }
                if missing or extra:
                    add_issue(
                        "warning",
                        "position_ref_mismatch",
                        f"Position file {pos_info['path']} reference mismatch: "
                        f"{len(missing)} on board but missing from position file, "
                        f"{len(extra)} in position file but not on board. "
                        "Mark parts left out on purpose as do-not-populate or excluded "
                        "from position files.",
                        file=pos_info["path"],
                        missing=missing[:20],
                        extra=extra[:20],
                    )
            except Exception as exc:  # noqa: BLE001
                ref_compare = {"status": "not_run", "reason": str(exc)}
                incomplete.append(f"position reference comparison could not run: {exc}")
                add_issue(
                    "warning",
                    "position_refs_unreadable",
                    f"Position file {pos_info['path']} could not be parsed for reference "
                    f"comparison: {exc}",
                    file=pos_info["path"],
                )
    coverage["position_ref_compare"] = ref_compare

    if schematic_path is not None:
        schematic_path = Path(schematic_path)
        try:
            cov_sch = {
                "path": str(schematic_path),
                "bytes": schematic_path.stat().st_size,
                "sha256": _sha256(schematic_path),
            }
            coverage["schematic"] = cov_sch
        except OSError as exc:
            incomplete.append(f"schematicPath could not be read: {exc}")
            add_issue(
                "warning",
                "schematic_unreadable",
                f"Could not read schematicPath {schematic_path}: {exc}",
                file=str(schematic_path),
            )
            coverage["schematic"] = {"path": str(schematic_path), "readable": False}

    errors = [i for i in issues if i["severity"] == "error"]
    warnings = [i for i in issues if i["severity"] == "warning"]
    if errors:
        verdict = "FAIL"
    elif incomplete:
        verdict = "INCOMPLETE"
    elif warnings:
        verdict = "REVIEW"
    else:
        verdict = "PASS"

    class_counts = {k: len(v) for k, v in sorted(by_class.items())}
    coverage.update(
        {
            "files_checked": len(classified),
            "classes": class_counts,
            "copper_layers": {
                "found": sorted(
                    c["path"] for c in copper
                ),
                "expected": expected_layers,
            },
            "incomplete_reasons": incomplete,
        }
    )
    summary = (
        f"{verdict}: {len(errors)} error(s), {len(warnings)} warning(s), "
        f"{len(incomplete)} incomplete comparison(s) across {len(classified)} file(s)."
    )
    return {
        "success": True,
        "verdict": verdict,
        "issues": issues,
        "coverage": coverage,
        "summary": summary,
        "files": [
            {
                "path": info["path"],
                "bytes": info["bytes"],
                "class": info["class"],
                "side": info["side"],
                "format": info["format"],
            }
            for info in classified
        ],
    }
