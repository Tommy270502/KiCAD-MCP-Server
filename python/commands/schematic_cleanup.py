"""Delete parts without leaving anything behind, and clear leftovers of earlier edits.

Deleting a part used to leave its no-connect marks in empty space. ERC then reports
``no_connect_dangling`` at a place where nothing is, possibly on another sheet than
the one being edited, which looks like a KiCad fault and is not.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from utils.file_io import read_text_preserve_newline
from utils.netlist_proof import Proof, prove, root_of, write_all
from utils.sheet_model import (
    LABEL_KINDS,
    Edits,
    Island,
    Item,
    Point,
    Sheet,
    fix_junctions,
    mm,
    prune,
    select_symbols,
    show,
    wire_edges,
)
from utils.sheet_project import Project

logger = logging.getLogger("kicad_interface")


def schematic_file(params: Dict[str, Any]) -> Tuple[Optional[Path], Dict[str, Any]]:
    """The schematicPath of a request, or the refusal to return."""
    given = params.get("schematicPath")
    if not given:
        return None, {"success": False, "message": "schematicPath is required"}
    path = Path(given)
    if not path.is_file():
        return None, {"success": False, "message": f"Schematic not found: {given}"}
    return path, {}


def describe(items: Iterable[Item]) -> str:
    """Several items in one line; wires are counted, the rest is named."""
    items = list(items)
    wires = [i for i in items if i.kind in ("wire", "junction")]
    named = [str(i) for i in items if i not in wires]
    if len(wires) == 1 or (wires and not named):
        named += [str(w) for w in wires if w.kind == "wire" or len(wires) == 1]
    elif wires:
        named.append(f"{len([w for w in wires if w.kind == 'wire'])} wires")
    return " + ".join(named)


def _same_twice(sheet: Sheet) -> List[Item]:
    """Every exact repeat of a wire, junction, label or mark, and zero-length wires."""
    seen: Set[Any] = set()
    repeats: List[Item] = []
    for item in sheet.of("wire", "bus", "junction", "no_connect", *LABEL_KINDS):
        ends: Tuple[Point, ...] = item.points
        if item.kind in ("wire", "bus"):
            if len(set(ends)) == 1:
                repeats.append(item)
                continue
            ends = tuple(sorted(ends))
        key = (item.kind, ends, item.name)
        if key in seen:
            repeats.append(item)
        seen.add(key)
    return repeats


def _why(item: Item) -> str:
    if item.kind in ("wire", "bus"):
        return "zero length" if len(set(item.points)) == 1 else "drawn twice"
    return "placed twice"


def find_leftovers(
    sheet: Sheet, pins_above: Iterable[str] = ()
) -> Tuple[List[Item], List[str], List[str]]:
    """(items to delete, a line for each find, lines about what is left alone).

    *pins_above* names the pins on the parent's sheet block: a hierarchical label
    with a pin there is one half of a connection and is reported, not deleted.
    """
    doomed: List[Item] = []
    lines: List[str] = []
    kept: List[str] = []
    for item in _same_twice(sheet):
        doomed.append(item)
        lines.append(f"{item}: {_why(item)}")
    if sheet.unknown_symbols:
        kept.append(
            "pins unknown (no symbol definition in the file): "
            + ", ".join(sheet.unknown_symbols)
            + "; unconnected items were not judged on this sheet"
        )
        return doomed, lines, kept
    above = set(pins_above)
    for island in sheet.islands():
        if not island.is_leftover:
            continue
        items = [i for i in island.items + island.power if i not in doomed]
        if not items:
            continue
        paired = [i.name for i in island.of("hierarchical_label") if i.name in above]
        if paired:
            kept.append(
                f'{describe(items)}: on nothing, but the parent sheet block has a pin "{paired[0]}"'
            )
            continue
        doomed += items
        if all(i.kind == "no_connect" for i in items):
            lines.append(f"{describe(items)}: on no pin")
        else:
            lines.append(f"{describe(items)}: connected to nothing")
    return doomed, lines, kept


def clean_schematic(params: Dict[str, Any]) -> Dict[str, Any]:
    """Remove leftovers from one sheet or from every sheet of the design."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    scope = params.get("scope", "project")
    if scope not in ("project", "sheet"):
        return {"success": False, "message": 'scope must be "project" or "sheet"'}
    dry_run = bool(params.get("dryRun", False))
    try:
        project = Project(path)
        if scope == "sheet":
            sheets = [u.sheet for u in project.uses_of(path)[:1]] or [Sheet.load(path)]
        else:
            sheets = list(project.sheets.values())
        texts: Dict[Path, Tuple[str, str]] = {}
        lines: List[str] = []
        kept: List[str] = []
        removed: List[Dict[str, Any]] = []
        count = 0
        for sheet in sheets:
            sheet_path = sheet.path or path
            where = project.label_of(sheet_path)
            doomed, found, left = find_leftovers(sheet, project.named_in_parents(sheet_path))
            kept += [f"{where}: {line}" for line in left]
            if not doomed:
                continue
            edits = Edits(sheet)
            for item in doomed:
                edits.delete(item)
                removed.append({"sheet": where, "kind": item.kind, "position": _xy(item.at)})
            touched = [p for i in doomed if i.kind == "wire" for p in i.points]
            texts[sheet_path] = (fix_junctions(edits.apply(), touched), sheet.newline)
            lines += [f"{where}: {line}" for line in found]
            count += len(doomed)
        looked = f"{len(sheets)} sheet{'s' if len(sheets) != 1 else ''}"
        notes = [f"left alone: {line}" for line in kept]
        if not texts:
            return {
                "success": True,
                "removed": [],
                "message": "\n".join([f"Nothing to clean on {looked}.", *notes]),
            }
        proof = prove(project.root_path, {p: t for p, (t, _) in texts.items()}, names=True)
        if proof.same is False:
            return {"success": False, "message": f"Nothing was changed. {proof.line}"}
        if not dry_run:
            write_all(texts)
        verb = "Would remove" if dry_run else "Removed"
        first = f"{verb} {count} leftover{'s' if count != 1 else ''} on {looked}. {proof.line}"
        return {
            "success": True,
            "removed": removed,
            "dryRun": dry_run,
            "message": "\n".join([first, *lines, *notes]),
        }
    except Exception as e:
        logger.exception("clean_schematic failed")
        return {"success": False, "message": f"Nothing was changed: {e}"}


def _xy(p: Point) -> Dict[str, float]:
    return {"x": float(mm(p[0])), "y": float(mm(p[1]))}


def _leads_to(island: Island) -> str:
    names = [str(p) for p in island.pins if p.is_part or p.is_sheet_pin]
    names += [str(i) for i in island.labels]
    names += [str(i) for i in island.power]
    more = f" and {len(names) - 3} more" if len(names) > 3 else ""
    return ", ".join(names[:3]) + more


def _missing(sheet: Sheet, missing: List[str], unit: Optional[int]) -> str:
    placed = {s.name for s in sheet.symbols}
    if unit is not None and missing[0] in placed:
        units = sorted({s.unit for s in sheet.symbols if s.name == missing[0]})
        return (
            f"Component '{missing[0]}' has no unit {unit} on this sheet; "
            f"units placed here: {', '.join(map(str, units))}"
        )
    here = sorted(n for n in placed if not n.startswith("#"))
    shown = ", ".join(here[:40]) + (f" and {len(here) - 40} more" if len(here) > 40 else "")
    return (
        f"{', '.join(repr(m) for m in missing)} not found in schematic {Path(sheet.path or '').name}; "
        f"nothing was deleted. Parts here: {shown or 'none'}. "
        "(delete_component removes PCB footprints.)"
    )


def delete_symbols(params: Dict[str, Any]) -> Dict[str, Any]:
    """delete_schematic_component: remove parts and the marks at their pins."""
    path, refusal = schematic_file(params)
    if path is None:
        return refusal
    references = params.get("references")
    reference = params.get("reference")
    if not references:
        references = [reference] if reference else []
    if isinstance(references, str) or not references:
        return {
            "success": False,
            "message": 'reference or references is required, e.g. references: ["R1", "C3"]',
        }
    references = list(dict.fromkeys(str(r) for r in references))
    unit = params.get("unit")
    if unit is not None and len(references) > 1:
        return {"success": False, "message": "unit goes with one reference, not with several"}
    cleanup = bool(params.get("cleanup", False))
    attached = bool(params.get("deleteAttachedLabels", False)) or cleanup
    text, newline = read_text_preserve_newline(path)
    sheet = Sheet(text, path, newline)
    doomed, missing = select_symbols(sheet, references, unit)
    if missing:
        return {"success": False, "message": _missing(sheet, missing, unit)}

    points = {p.at for s in doomed for p in s.pins}
    touched: Set[int] = set()  # items that were connected to a doomed pin
    for island in sheet.islands():
        if any(p.owner in doomed for p in island.pins):
            touched |= {i.start for i in island.items + island.power if i not in doomed}
    edits = Edits(sheet)
    for symbol in doomed:
        edits.delete(symbol)
    # The rest of the sheet, as it is without the parts.
    rest = Sheet(text, path, newline)
    rest.items = [i for i in rest.items if i.start not in {s.start for s in doomed}]
    above: Set[str] = set()
    if any(i.kind == "hierarchical_label" for i in rest.items):
        above = set(Project(path).named_in_parents(path))

    marks: List[Item] = []
    labels: List[Item] = []
    extra: List[str] = []
    open_ends: List[str] = []
    junctions: Set[Point] = set()
    for island in rest.islands():
        members = island.items + island.power
        if not any(i.start in touched for i in members):
            continue
        if not island.pins or all(p.owner.is_power for p in island.pins):
            for mark in island.of("no_connect"):
                marks.append(mark)
                edits.delete(mark)
            members = [i for i in members if i.kind != "no_connect"]
        if island.is_leftover:
            if not members:
                continue
            paired = [i.name for i in island.of("hierarchical_label") if i.name in above]
            if paired:
                extra.append(
                    f'left: {describe(members)}; the parent sheet block still has a pin "{paired[0]}" (delete the label, then sync_sheet_pins on the parent)'
                )
                continue
            if attached and not island.wires and all(i.kind in LABEL_KINDS for i in members):
                labels += members
                for item in members:
                    edits.delete(item)
            elif cleanup:
                extra.append(f"removed: {describe(members)}")
                for item in members:
                    edits.delete(item)
            else:
                open_ends.append(describe(members))
            continue
        if not island.anchored:
            extra.append(f"left: {describe(members)}, which still joins two nets or carries a flag")
            continue
        edges = wire_edges(island)
        degree: Dict[Point, int] = {}
        for e in edges:
            degree[e.a] = degree.get(e.a, 0) + 1
            degree[e.b] = degree.get(e.b, 0) + 1
        held = {p.at for p in island.pins}
        held |= {q for i in island.items if i.kind not in ("wire", "junction") for q in i.points}
        ends = [p for p in sorted(points) if degree.get(p) == 1 and p not in held]
        if not ends:
            junctions |= {p for p in points if p in degree}
            continue
        if cleanup:
            free = {p for p, n in degree.items() if n == 1 and p not in ends}
            left = prune(edges, held | free)
            edits.keep_edges(edges, left)
            junctions |= {q for e in edges for q in (e.a, e.b)}
            extra.append(
                "removed: open wire from "
                + ", ".join(show(p) for p in ends)
                + f" back to the net of {_leads_to(island)}"
            )
        else:
            open_ends += [f"wire end {show(p)}, leads to {_leads_to(island)}" for p in ends]

    new_text = edits.apply()
    if junctions:
        new_text = fix_junctions(new_text, junctions)
    proof = prove_without(path, new_text, {s.name for s in doomed})
    if proof.same is False:
        return {"success": False, "message": f"Nothing was deleted. {proof.line}"}
    write_all({path: (new_text, newline)})

    names = ", ".join(references) + (f" unit {unit}" if unit is not None else "")
    first = (
        f"Deleted {names} ({len(doomed)} symbol{'s' if len(doomed) != 1 else ''}) from {path.name}."
    )
    if marks:
        first += (
            f" Also removed {len(marks)} no-connect mark{'s' if len(marks) != 1 else ''} at "
            + ", ".join(show(m.at) for m in marks)
            + "."
        )
    lines = [first]
    if labels:
        lines.append("removed: " + ", ".join(str(i) for i in labels))
    lines += extra
    if open_ends:
        lines.append("Now ending in nothing (cleanup: true removes these with the parts):")
        lines += open_ends
        lines.append("clean_schematic removes what is connected to nothing at all.")
    if proof.same is None:
        lines.append(proof.line)
    result: Dict[str, Any] = {
        "success": True,
        "reference": references[0],
        "references": references,
        "deleted_count": len(doomed),
        "schematic": str(path),
        "removedNoConnects": [_xy(m.at) for m in marks],
        "endingInNothing": open_ends,
        "message": "\n".join(lines),
    }
    if attached:
        result["deleted_labels"] = [
            {"text": i.name, "type": i.kind, "position": _xy(i.at)} for i in labels
        ]
        result["deleted_label_count"] = len(labels)
        unknown = [s.name for s in doomed if not s.known]
        if unknown:
            result["labelCleanupWarning"] = (
                f"no symbol definition for {', '.join(unknown)}: their pins are unknown"
            )
    return result


def prove_without(path: Path, text: str, references: Set[str]) -> Proof:
    """The other pins keep their nets when *references* are deleted."""
    return prove(root_of(path), {path: text}, ignore=references)
