"""The files JLCPCB's order form takes, made from a saved board and schematic.

Three uploads: a zip with the Gerbers and drill files, a BOM and a CPL
(pick-and-place list).  KiCad's own exports are not in JLCPCB's format, so the
last two are rebuilt from KiCad's position file and parts list.  Nothing is
ever uploaded.

The formats follow JLCPCB's help pages (read 2026-12-22): RS-274X Gerbers with
X2 attributes and Protel extensions, Excellon drill files in millimetres with
plated and non-plated holes apart, coordinates in millimetres and rotations
counter-clockwise.  They say nothing about parts on the back; the KiCad plugin
they recommend (Fabrication Toolkit) turns those into 180 minus the rotation.
"""

from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from commands import manufacturing as m
from commands import quality as q

BOM_HEADER = ["Comment", "Designator", "Footprint", "LCSC Part #"]
CPL_HEADER = ["Designator", "Mid X", "Mid Y", "Layer", "Rotation"]

# Layers a fab needs besides the copper ones; the rest are notes for people.
FAB_LAYERS = ("F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.Mask", "B.Mask", "Edge.Cuts")

# Names people give the part number field, the first one with a value wins.
LCSC_FIELDS = (
    "LCSC",
    "LCSC Part #",
    "LCSC Part",
    "LCSC PN",
    "LCSC Part Number",
    "JLCPCB Part #",
    "JLCPCB Part",
    "JLC",
)
_LCSC_RE = re.compile(r"C\d+")

ISSUES = {
    "missing_lcsc": "No LCSC part number: JLCPCB asks you to pick these parts by hand.",
    "invalid_lcsc": "Not an LCSC part number (C followed by digits), so JLCPCB cannot match it.",
    "not_in_bom": "On the board but not in the schematic's parts list, so not placed. Add the "
    "symbol, or exclude the footprint from the BOM and position files if that is meant.",
    "not_on_board": "In the schematic but not on the board. Update the board from the schematic.",
    "duplicate_reference": "More than one footprint has this reference.",
}


def _natural(ref: str) -> List[Any]:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref)]


def _rotation(row: Dict[str, str]) -> str:
    angle = float(row["Rot"])
    if row["Side"] != "top":
        angle = 180 - angle  # JLCPCB looks at both sides from above
    return f"{round(angle % 360, 3) % 360:g}"


def assembly_lists(
    positions: List[Dict[str, str]],
    parts: Optional[List[Dict[str, str]]],
    footprints: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """BOM and CPL lines for the parts to place, the parts left out, and the issues.

    ``positions`` are the lines of KiCad's position file, ``parts`` those of
    its parts list (None without a schematic) and ``footprints`` the board's
    ``{"reference", "attributes"}``.
    """
    flags: Dict[str, set] = {}
    for fp in footprints:
        flags.setdefault(fp["reference"], set()).update(fp["attributes"])
    position = {row["Ref"]: row for row in positions}
    bom = None if parts is None else {row["Reference"]: row for row in parts}
    issues: Dict[str, List[str]] = {kind: [] for kind in ISSUES}
    not_placed = []
    placed = []

    for ref in sorted(position.keys() | flags.keys() | (bom or {}).keys(), key=_natural):
        row = (bom or {}).get(ref)
        flag = flags.get(ref, set())
        reason = ""
        if "dnp" in flag or (row and row["DNP"]):
            reason = "marked do not populate"
        elif row and row["Value"].strip().upper() == "DNP":
            reason = "its value says DNP"
        elif row and ref not in flags:
            if row["Off board"]:
                reason = "excluded from the board"
            else:
                issues["not_on_board"].append(ref)
        elif ref not in position:
            # A mounting hole or a logo is out of both lists: not a part at all.
            reason = "excluded from position files" if row else ""
        elif bom is not None and not row:
            if "exclude_from_bom" in flag:
                reason = "excluded from the BOM"
            else:
                issues["not_in_bom"].append(ref)
        else:
            placed.append(ref)
        if reason:
            not_placed.append({"reference": ref, "reason": reason})

    count = Counter(row["Ref"] for row in positions)
    issues["duplicate_reference"] = [ref for ref in placed if count[ref] > 1]

    lines: Dict[tuple, List[str]] = {}
    for ref in placed if bom is not None else []:
        row = bom[ref]
        number = row["LCSC"].strip().upper()
        if not number:
            issues["missing_lcsc"].append(ref)
        elif not _LCSC_RE.fullmatch(number):
            issues["invalid_lcsc"].append(ref)
        key = (row["Value"], row["Footprint"].rpartition(":")[2], number)
        lines.setdefault(key, []).append(ref)

    return {
        "bom": (
            None
            if bom is None
            else [[value, ",".join(refs), fp, lcsc] for (value, fp, lcsc), refs in lines.items()]
        ),
        "cpl": [
            [
                ref,
                f"{float(position[ref]['PosX']):.4f}",
                f"{float(position[ref]['PosY']):.4f}",
                "Top" if position[ref]["Side"] == "top" else "Bottom",
                _rotation(position[ref]),
            ]
            for ref in placed
        ],
        "not_placed": not_placed,
        "issues": [
            {
                "kind": kind,
                "references": [ref or "(no reference)" for ref in refs],
                "detail": ISSUES[kind],
            }
            for kind, refs in issues.items()
            if refs
        ],
    }


def _read_csv(path: Path) -> List[Dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _write_csv(path: Path, header: List[str], rows: Iterable[List[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        csv.writer(handle).writerows([header, *rows])


def _layers(board: Any) -> List[str]:
    names = [str(entry[1]) for entry in q.child(board, "layers")[1:]]
    return [n for n in names if n.endswith(".Cu")] + [n for n in FAB_LAYERS if n in names]


def export_jlcpcb_package(
    board_path: Path,
    output_dir: Path,
    *,
    schematic_path: Optional[Path] = None,
    lcsc_field: Optional[str] = None,
    force: bool = False,
    run_cli: m.CliRunner,
) -> Dict[str, Any]:
    """Write the package into ``output_dir``; see the module docstring."""
    board_path, out = Path(board_path), Path(output_dir)
    schematic = Path(schematic_path) if schematic_path else None
    for path in filter(None, (board_path, schematic)):
        if not path.is_file():
            return {"success": False, "message": f"File not found: {path}"}
    refusal = m._output_refusal(out, force)
    if refusal:
        return {"success": False, "message": refusal}
    board = q.parse_sexp(board_path)
    out.mkdir(parents=True, exist_ok=True)
    before = m._snapshot_outputs(out)
    stem = board_path.stem
    failed: List[Dict[str, Any]] = []
    uploads: Dict[str, str] = {}

    def run(args: List[str], made: Path) -> bool:
        """Run one export; it must leave something new at ``made``."""
        result = run_cli(args)
        reason = (
            ""
            if result.get("success")
            else (result.get("message") or result.get("stderr") or result.get("stdout") or "failed")
        )
        if not reason and not (m._changed_files(out, before) if made == out else made.is_file()):
            reason = "kicad-cli wrote no file"
        if reason:
            failed.append(
                {"step": args[2], "returncode": result.get("returncode"), "reason": reason[-500:]}
            )
        return not reason

    folder = os.path.join(out, "")
    known = run_cli(["pcb", "export", "gerbers", "--help"]).get("stdout") or ""
    options = [o for o in ("--subtract-soldermask", "--check-zones") if o in known]
    gerbers = run(
        ["pcb", "export", "gerbers", "-o", folder, "--layers", ",".join(_layers(board))]
        + options
        + [str(board_path)],
        out,
    )
    # fmt: off
    drill = run(
        ["pcb", "export", "drill", "-o", folder, "--format", "excellon", "--drill-origin", "absolute",
         "--excellon-units", "mm", "--excellon-zeros-format", "decimal", "--excellon-separate-th",
         str(board_path)],
        out,
    )
    # fmt: on
    if gerbers and drill:
        plots = [
            p for p in m._changed_files(out, before) if p.suffix not in (".gbrjob", ".json", ".zip")
        ]
        uploads["gerbers"] = f"{stem}_gerbers.zip"
        with zipfile.ZipFile(out / uploads["gerbers"], "w", zipfile.ZIP_DEFLATED) as archive:
            for path in plots:
                archive.write(path, path.name)

    lists: Dict[str, Any] = {"cpl": [], "not_placed": [], "issues": []}
    with tempfile.TemporaryDirectory() as tmp:
        pos, bom = Path(tmp) / "pos.csv", Path(tmp) / "bom.csv"
        # fmt: off
        has_pos = run(
            ["pcb", "export", "pos", "-o", str(pos), "--format", "csv", "--units", "mm",
             "--side", "both", str(board_path)],
            pos,
        )
        columns = {name: name for name in ("Reference", "Value", "Footprint")}
        columns |= {"DNP": "${DNP}", "Off board": "${EXCLUDE_FROM_BOARD}"}
        numbers = [lcsc_field] if lcsc_field else list(LCSC_FIELDS)
        columns |= {name: name for name in numbers}
        has_bom = schematic is not None and run(
            ["sch", "export", "bom", "-o", str(bom), "--fields",
             ",".join(columns.values()), "--labels", ",".join(columns),
             "--ref-range-delimiter", "", str(schematic)],
            bom,
        )
        # fmt: on
        parts = None
        if has_bom:
            parts = _read_csv(bom)
            for row in parts:
                row["LCSC"] = next((row[name] for name in numbers if row[name].strip()), "")
        if has_pos:
            lists = assembly_lists(_read_csv(pos), parts, q.board_footprints(board))
            uploads["cpl"] = f"{stem}_CPL_JLCPCB.csv"
            _write_csv(out / uploads["cpl"], CPL_HEADER, lists["cpl"])
            if has_bom:
                uploads["bom"] = f"{stem}_BOM_JLCPCB.csv"
                _write_csv(out / uploads["bom"], BOM_HEADER, lists["bom"])

    new = [p for p in m._changed_files(out, before) if p.name != "manifest.json"]
    files = [
        {"file": p.relative_to(out).as_posix(), "bytes": p.stat().st_size, "sha256": m._sha256(p)}
        for p in new
    ]
    old = sorted(before.keys() - {f["file"] for f in files} - {"manifest.json"})
    result = {
        "success": not failed,
        "complete": not failed,
        "output_dir": str(out),
        "uploads": uploads,
        "placed": len(lists["cpl"]),
        "not_placed": lists["not_placed"],
        "issues": lists["issues"],
        "failed_steps": failed,
        "files": files,
        "message": "Nothing was uploaded. Solve the issues, then compare every part's side and "
        "rotation with JLCPCB's placement preview before ordering.",
    }
    if old:
        result["old_files"] = old
    (out / "manifest.json").write_text(
        json.dumps(
            {
                "board": {"path": str(board_path), "sha256": m._sha256(board_path)},
                "schematic": schematic and {"path": str(schematic), "sha256": m._sha256(schematic)},
                "uploads": uploads,
                "not_placed": lists["not_placed"],
                "issues": lists["issues"],
                "failed_steps": failed,
                "files": files,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return result
