"""Read-only structure audits for saved KiCad files.

Everything in this module reads saved files as S-expressions; nothing imports
``pcbnew`` and nothing writes.  Three audits live here:

* :func:`audit_stackup` -- copper layers table, ``(setup (stackup ...))`` rows,
  board thickness and consistency flags.
* :func:`audit_library_tables` -- project/global ``fp-lib-table`` and
  ``sym-lib-table`` entries, URI resolution, and library prefixes referenced
  by a board/schematic that are not declared in any table.
* :func:`validate_board_file` -- structural validation of a saved
  ``.kicad_pcb``: required top-level forms, layer names, net codes, track/via/
  zone/ footprint references and coordinates.

Every result carries a ``coverage`` dict naming what was and was not checked.
Heuristics (stackup symmetry) are labelled; verdicts never claim DRC or
geometry validation.
"""

from __future__ import annotations

import fnmatch
import math
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from commands import quality as q

_ENV_PLACEHOLDERS = (
    "KICAD10_FOOTPRINT_DIR",
    "KICAD10_SYMBOL_DIR",
    "KICAD_FOOTPRINT_DIR",
    "KICAD_SYMBOL_DIR",
)
_VAR_RE = re.compile(r"\$\{([^}]+)\}")


# ---------------------------------------------------------------------------
# Small scalar / node helpers
# ---------------------------------------------------------------------------


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _int_code(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            try:
                return int(text)
            except ValueError:
                return None
    return None


def _finite(value: Any) -> bool:
    number = _num(value)
    return number is not None and math.isfinite(number)


def _flag(kind: str, severity: str, detail: str, **extra: Any) -> Dict[str, Any]:
    return {"kind": kind, "severity": severity, "detail": detail, **extra}


def _coverage(scope: str, **extra: Any) -> Dict[str, Any]:
    return {"scope": scope, **extra}


# ---------------------------------------------------------------------------
# Layers table / stackup
# ---------------------------------------------------------------------------


def _layers_table(board: Any) -> List[Dict[str, Any]]:
    """Rows of the top-level ``(layers ...)`` table, in file order."""
    node = q.child(board, "layers")
    out: List[Dict[str, Any]] = []
    if not isinstance(node, list):
        return out
    for item in node[1:]:
        if not isinstance(item, list) or len(item) < 2 or not isinstance(item[1], str):
            continue
        number = item[0]
        out.append(
            {
                "number": (
                    number
                    if isinstance(number, int) and not isinstance(number, bool)
                    else _text(number)
                ),
                "name": str(item[1]),
                "type": _text(item[2]) if len(item) > 2 else "",
                "alias": _text(item[3]) if len(item) > 3 else "",
            }
        )
    return out


def _layer_category(type_text: str, name: str) -> str:
    kind = type_text.strip().lower()
    lname = name.strip().lower()
    if kind == "copper" or lname.endswith(".cu"):
        return "copper"
    if (
        kind in ("core", "prepreg", "dielectric")
        or "dielectric" in kind
        or lname.startswith("dielectric")
    ):
        return "dielectric"
    if "mask" in kind:
        return "mask"
    if "paste" in kind:
        return "paste"
    if "silk" in kind:
        return "silk"
    return "other"


def _stackup_records(stackup: Any) -> List[Dict[str, Any]]:
    """Parsed ``(layer "..." (type ...) (thickness ...))`` rows of a stackup."""
    records: List[Dict[str, Any]] = []
    if not isinstance(stackup, list):
        return records
    for node in q.children(stackup, "layer"):
        name = str(node[1]) if len(node) > 1 and isinstance(node[1], str) else ""
        type_text = _text(q.atom(node, "type", 1))
        raw = q.atom(node, "thickness", 1)
        number = _num(raw) if raw is not None else None
        problem: Optional[str] = None
        if raw is None:
            problem = "missing"
        elif number is None or not math.isfinite(number):
            problem = "invalid"
        elif number <= 0:
            problem = "non_positive"
        records.append(
            {
                "name": name,
                "type": type_text,
                "category": _layer_category(type_text, name),
                "raw": raw,
                "thicknessMm": (
                    round(number, 6) if number is not None and math.isfinite(number) else None
                ),
                "problem": problem,
            }
        )
    return records


def audit_stackup(board_path: Path) -> Dict[str, Any]:
    """Audit the saved board's layers table, stackup and thickness consistency."""
    coverage = _coverage(
        "Saved .kicad_pcb top-level (layers ...), (setup (stackup ...)) and (general (thickness ...)) only.",
        tolerance_mm=0.05,
        verdict_rule=(
            "verdict 'issues' only for a real inconsistency: copper layer count/name mismatch, "
            "stackup thickness mismatch against general thickness, or an invalid (zero/negative/"
            "unparseable) thickness. missing_stackup, missing copper/dielectric thickness and the "
            "asymmetric_buildup heuristic are warnings and do not fail the audit."
        ),
        note=(
            "total_thickness_mm sums every stackup row that has a thickness, including mask/paste/"
            "silk rows when present; copper_dielectric_total_mm and thickness_diff_mm exclude "
            "non-copper/dielectric rows. asymmetric_buildup compares the mirrored copper/dielectric "
            "thickness sequence and is a heuristic, not a manufacturer DFM check."
        ),
    )
    try:
        board = q.parse_sexp(board_path)
    except Exception as exc:  # noqa: BLE001
        return {
            "success": False,
            "message": f"Could not read or parse board file {board_path}: {exc}",
            "coverage": {**coverage, "error": str(exc)},
        }
    if q.head(board) != "kicad_pcb":
        return {
            "success": False,
            "message": f"{board_path} root element is ({q.head(board) or '?'} ...), not (kicad_pcb ...)",
            "coverage": coverage,
        }

    layers = _layers_table(board)
    copper_layers = [layer for layer in layers if layer["name"].endswith(".Cu")]
    copper_names = {layer["name"] for layer in copper_layers}

    stackup = q.child(q.child(board, "setup") or [], "stackup")
    stackup_present = stackup is not None
    records = _stackup_records(stackup) if stackup_present else []

    flags: List[Dict[str, Any]] = []
    layers_missing_thickness = [r["name"] for r in records if r["problem"] == "missing"]
    invalid_thickness = [r for r in records if r["problem"] in ("invalid", "non_positive")]

    if not stackup_present:
        flags.append(
            _flag(
                "missing_stackup",
                "warning",
                "No (setup (stackup ...)) section; KiCad falls back to its default stackup. "
                "This is normal for most boards and is not a failure.",
            )
        )
    else:
        stackup_copper = [r for r in records if r["category"] == "copper"]
        stackup_copper_names = [r["name"] for r in stackup_copper]
        if len(stackup_copper_names) != len(copper_names):
            flags.append(
                _flag(
                    "copper_count_mismatch",
                    "error",
                    f"Layers table declares {len(copper_names)} copper layer(s) "
                    f"({sorted(copper_names)}) but the stackup lists {len(stackup_copper_names)} "
                    f"({stackup_copper_names}).",
                    layers_table_copper=sorted(copper_names),
                    stackup_copper=stackup_copper_names,
                )
            )
        elif set(stackup_copper_names) != copper_names:
            flags.append(
                _flag(
                    "copper_layer_name_mismatch",
                    "error",
                    f"Layers table copper names {sorted(copper_names)} differ from the stackup's "
                    f"{sorted(stackup_copper_names)}.",
                    layers_table_copper=sorted(copper_names),
                    stackup_copper=stackup_copper_names,
                )
            )

        missing_critical = [
            r["name"]
            for r in records
            if r["problem"] == "missing" and r["category"] in ("copper", "dielectric")
        ]
        if missing_critical:
            flags.append(
                _flag(
                    "missing_thickness",
                    "warning",
                    f"Copper/dielectric stackup row(s) without a thickness value: {missing_critical}.",
                    layers=missing_critical,
                )
            )
        if invalid_thickness:
            flags.append(
                _flag(
                    "invalid_thickness",
                    "error",
                    "Stackup row(s) with an unparseable, non-finite or non-positive thickness.",
                    layers=[
                        {"name": r["name"], "value": _text(r["raw"]), "problem": r["problem"]}
                        for r in invalid_thickness
                    ],
                )
            )

        comparable = [
            r for r in records if r["category"] in ("copper", "dielectric") and r["problem"] is None
        ]
        if len(comparable) >= 2 and len(comparable) == len(
            [r for r in records if r["category"] in ("copper", "dielectric")]
        ):
            sequence = [r["thicknessMm"] for r in comparable]
            if any(abs(a - b) > 1e-3 for a, b in zip(sequence, list(reversed(sequence)))):
                flags.append(
                    _flag(
                        "asymmetric_buildup",
                        "warning",
                        f"Copper/dielectric thickness sequence top-to-bottom {sequence} is not "
                        "mirrored (heuristic only; compare against the fabricator's stackup).",
                        sequence_mm=sequence,
                        heuristic=True,
                    )
                )

    thickness_values = [
        r["thicknessMm"]
        for r in records
        if r["thicknessMm"] is not None and r["problem"] != "invalid"
    ]
    total_thickness = round(sum(thickness_values), 4) if thickness_values else None

    cd_values = [
        r["thicknessMm"]
        for r in records
        if r["thicknessMm"] is not None
        and r["problem"] != "invalid"
        and r["category"] in ("copper", "dielectric")
    ]
    copper_dielectric_total = round(sum(cd_values), 4) if cd_values else None

    general = q.child(board, "general")
    board_thickness_raw = q.atom(general, "thickness", 1) if general is not None else None
    board_thickness = _num(board_thickness_raw) if board_thickness_raw is not None else None
    if board_thickness is not None and not math.isfinite(board_thickness):
        board_thickness = None

    thickness_diff = None
    if board_thickness is not None:
        basis = copper_dielectric_total if copper_dielectric_total is not None else total_thickness
        if basis is not None:
            thickness_diff = round(basis - board_thickness, 4)
            if abs(thickness_diff) > 0.05 and stackup_present:
                flags.append(
                    _flag(
                        "thickness_mismatch",
                        "error",
                        f"Stackup copper+dielectric thickness {basis} mm differs from general board "
                        f"thickness {board_thickness} mm by {thickness_diff} mm "
                        f"(tolerance 0.05 mm).",
                        stackup_mm=basis,
                        board_thickness_mm=board_thickness,
                        diff_mm=thickness_diff,
                    )
                )

    has_error = any(flag["severity"] == "error" for flag in flags)
    return {
        "success": True,
        "path": str(board_path),
        "verdict": "issues" if has_error else "ok",
        "copper_layer_count": len(copper_layers),
        "copper_layers": copper_layers,
        "stackup_present": stackup_present,
        "stackup_layers": [
            {"name": r["name"], "type": r["type"], "thicknessMm": r["thicknessMm"]} for r in records
        ],
        "board_thickness_mm": board_thickness,
        "total_thickness_mm": total_thickness,
        "copper_dielectric_total_mm": copper_dielectric_total,
        "thickness_diff_mm": thickness_diff,
        "thickness_tolerance_mm": 0.05,
        "layers_missing_thickness": layers_missing_thickness,
        "flags": flags,
        "coverage": coverage,
    }


# ---------------------------------------------------------------------------
# Library tables
# ---------------------------------------------------------------------------


def _expand_uri(
    uri: str, table_path: Path, project_dir: Path, is_project_table: bool
) -> Tuple[str, bool, bool]:
    """Expand ``${VAR}`` placeholders and ``~``.

    Returns ``(expanded_uri, unresolved_variable, expanded)``.  Only the
    explicitly supported KiCad library variables, ``KIPRJMOD`` (project tables
    only), other process environment variables and ``~`` are expanded.
    """
    supported = {name: os.environ.get(name) for name in _ENV_PLACEHOLDERS}

    def substitute(match: re.Match) -> str:
        var = match.group(1)
        if var == "KIPRJMOD":
            return str(project_dir) if is_project_table else match.group(0)
        value = supported.get(var)
        if value:
            return value
        env_value = os.environ.get(var)
        if env_value:
            return env_value
        return match.group(0)

    expanded = _VAR_RE.sub(substitute, uri)
    unresolved = bool(_VAR_RE.search(expanded))
    if not unresolved:
        if expanded.startswith("~"):
            expanded = os.path.expanduser(expanded)
        path = Path(expanded)
        if not path.is_absolute():
            path = table_path.parent / path
        expanded = str(path)
        expanded_flag = True
    else:
        expanded_flag = False
    return expanded, unresolved, expanded_flag


def _parse_library_table(path: Path, root_name: str) -> Tuple[List[Dict[str, str]], Optional[str]]:
    try:
        node = q.parse_sexp(path)
    except Exception as exc:  # noqa: BLE001
        return [], f"could not parse table: {exc}"
    if q.head(node) != root_name:
        return [], f"root element is ({q.head(node) or '?'} ...), expected ({root_name} ...)"
    entries: List[Dict[str, str]] = []
    for lib in q.children(node, "lib"):
        entries.append(
            {
                "name": _text(q.atom(lib, "name", 1)),
                "type": _text(q.atom(lib, "type", 1)),
                "uri": _text(q.atom(lib, "uri", 1)),
            }
        )
    return entries, None


def _inspect_table(
    path: Path,
    source: str,
    kind: str,
    project_dir: Path,
    is_project_table: bool,
    parse_errors: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    root_name = "fp_lib_table" if kind == "footprint" else "sym_lib_table"
    entries, error = _parse_library_table(path, root_name)
    if error is not None:
        parse_errors.append({"path": str(path), "error": error})
        return None

    missing_paths: List[str] = []
    empty_paths: List[str] = []
    unresolved_paths: List[str] = []
    not_checked: List[Dict[str, Any]] = []
    public_entries: List[Dict[str, Any]] = []
    names: List[str] = []

    for entry in entries:
        name, entry_type, uri = entry["name"], entry["type"], entry["uri"]
        if name:
            names.append(name)
        expanded_uri, unresolved, _ = _expand_uri(uri, path, project_dir, is_project_table)
        record: Dict[str, Any] = {
            "name": name,
            "type": entry_type,
            "uri": uri,
            "resolved_path": expanded_uri,
            "status": "not_checked",
        }
        if entry_type.strip().lower() != "kicad":
            note = f"Library type {entry_type!r} is not a local KiCad library; path not validated."
            record["note"] = note
            not_checked.append({"name": name, "type": entry_type, "uri": uri, "note": note})
        elif not uri.strip():
            record["status"] = "missing"
            record["note"] = "Entry has an empty URI."
            missing_paths.append("")
        elif unresolved:
            record["status"] = "unresolved_variable"
            record["note"] = "A ${VAR} placeholder could not be expanded."
            unresolved_paths.append(expanded_uri)
            missing_paths.append(expanded_uri)
        else:
            target = Path(expanded_uri)
            try:
                exists = target.exists()
            except OSError:
                exists = False
            if not exists:
                record["status"] = "missing"
                missing_paths.append(expanded_uri)
            elif target.is_dir():
                try:
                    non_empty = any(target.iterdir())
                except OSError:
                    non_empty = False
                if non_empty:
                    record["status"] = "ok"
                else:
                    record["status"] = "empty"
                    empty_paths.append(expanded_uri)
            elif target.is_file():
                try:
                    non_empty = target.stat().st_size > 0
                except OSError:
                    non_empty = False
                if non_empty:
                    record["status"] = "ok"
                else:
                    record["status"] = "empty"
                    empty_paths.append(expanded_uri)
            else:
                record["status"] = "missing"
                missing_paths.append(expanded_uri)
        public_entries.append(record)

    return {
        "source": source,
        "kind": kind,
        "path": str(path),
        "entry_count": len(entries),
        "missing_paths": missing_paths,
        "empty_paths": empty_paths,
        "unresolved_paths": unresolved_paths,
        "not_checked": not_checked,
        "library_names": names,
        "entries": public_entries,
    }


def _prefix_of(lib_id: str) -> Optional[str]:
    if ":" not in lib_id:
        return None
    prefix = lib_id.split(":", 1)[0].strip()
    return prefix or None


def audit_library_tables(
    project_path: Path,
    board_path: Optional[Path] = None,
    schematic_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Audit project/global library tables and library prefixes used by files."""
    home = Path(os.path.expanduser("~"))
    config_root = home / ".config" / "kicad"
    coverage = _coverage(
        "Library tables and referenced library prefixes only; no symbol/footprint content validation.",
        project_tables=("fp-lib-table", "sym-lib-table"),
        global_tables_glob=str(config_root / "*" / "fp-lib-table") + " and sym-lib-table",
        env_placeholders=list(_ENV_PLACEHOLDERS) + ["KIPRJMOD (project tables only)", "~"],
        note=(
            "Placeholders are expanded from the process environment (plus KIPRJMOD and ~). "
            "KiCad's built-in path variables may not be set outside KiCad; unresolved entries are "
            "reported as unresolved_variable and in missing_paths rather than guessed. "
            "Only type 'KiCad' entries are checked for existence/non-emptiness; plugin, remote and "
            "(type 'Table') indirection entries are listed in not_checked. Global tables are read "
            "from ~/.config/kicad/*/ only."
        ),
    )

    raw_project = Path(project_path)
    if raw_project.is_file():
        project_dir = raw_project.parent
    elif raw_project.is_dir():
        project_dir = raw_project
    else:
        project_dir = raw_project.parent if raw_project.suffix else raw_project
    if not project_dir.is_dir():
        return {
            "success": False,
            "verdict": "INCOMPLETE",
            "message": f"Project path is not a directory: {project_dir}",
            "tables": [],
            "referenced_not_in_tables": {"footprints": [], "symbols": []},
            "coverage": coverage,
        }

    parse_errors: List[Dict[str, Any]] = []
    missing_tables: List[str] = []
    tables: List[Dict[str, Any]] = []
    fp_names: set = set()
    sym_names: set = set()

    project_specs = (
        ("footprint", "fp-lib-table"),
        ("symbol", "sym-lib-table"),
    )
    for kind, filename in project_specs:
        path = project_dir / filename
        if not path.is_file():
            missing_tables.append(str(path))
            continue
        table = _inspect_table(path, "project", kind, project_dir, True, parse_errors)
        if table is not None:
            tables.append(table)
            if kind == "footprint":
                fp_names.update(table["library_names"])
            else:
                sym_names.update(table["library_names"])

    for kind, filename in (("footprint", "fp-lib-table"), ("symbol", "sym-lib-table")):
        for path in sorted(config_root.glob(f"*/{filename}")):
            if not path.is_file():
                continue
            table = _inspect_table(path, "global", kind, project_dir, False, parse_errors)
            if table is not None:
                tables.append(table)
                if kind == "footprint":
                    fp_names.update(table["library_names"])
                else:
                    sym_names.update(table["library_names"])

    referenced_not_in_tables: Dict[str, List[str]] = {"footprints": [], "symbols": []}
    read_errors: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {
        "project_tables": sum(1 for t in tables if t["source"] == "project"),
        "global_tables": sum(1 for t in tables if t["source"] == "global"),
        "entries": sum(t["entry_count"] for t in tables),
        "board_footprints": 0,
        "board_prefixes": 0,
        "schematic_symbols": 0,
        "schematic_prefixes": 0,
    }

    if board_path is not None:
        try:
            board = q.parse_sexp(board_path)
        except Exception as exc:  # noqa: BLE001
            read_errors.append({"path": str(board_path), "role": "board", "error": str(exc)})
        else:
            fps = q.board_footprints(board)
            counts["board_footprints"] = len(fps)
            prefixes: set = set()
            for fp in fps:
                lib_id = str(fp.get("lib_id") or "")
                if not lib_id:
                    continue
                prefix = _prefix_of(lib_id)
                if prefix:
                    prefixes.add(prefix)
            counts["board_prefixes"] = len(prefixes)
            referenced_not_in_tables["footprints"] = sorted(
                prefix for prefix in prefixes if prefix not in fp_names
            )

    if schematic_path is not None:
        try:
            schematic = q.parse_sexp(schematic_path)
        except Exception as exc:  # noqa: BLE001
            read_errors.append(
                {"path": str(schematic_path), "role": "schematic", "error": str(exc)}
            )
        else:
            comps = q.schematic_components(schematic)
            counts["schematic_symbols"] = len(comps)
            prefixes = set()
            for comp in comps:
                lib_id = str(comp.get("lib_id") or "")
                if not lib_id:
                    continue
                prefix = _prefix_of(lib_id)
                if prefix:
                    prefixes.add(prefix)
            counts["schematic_prefixes"] = len(prefixes)
            referenced_not_in_tables["symbols"] = sorted(
                prefix for prefix in prefixes if prefix not in sym_names
            )

    missing_any = any(t["missing_paths"] or t["empty_paths"] for t in tables)
    unresolved_any = any(t["unresolved_paths"] for t in tables)
    references_missing = bool(
        referenced_not_in_tables["footprints"] or referenced_not_in_tables["symbols"]
    )

    if parse_errors or read_errors or not tables:
        verdict = "INCOMPLETE"
    elif missing_any or references_missing:
        verdict = "issues"
    elif unresolved_any:
        verdict = "issues"
    else:
        verdict = "ok"

    result: Dict[str, Any] = {
        "success": True,
        "verdict": verdict,
        "project_dir": str(project_dir),
        "tables": tables,
        "missing_tables": missing_tables,
        "referenced_not_in_tables": referenced_not_in_tables,
        "summary": counts,
        "parse_errors": parse_errors,
        "read_errors": read_errors,
        "coverage": coverage,
    }
    if not tables and not parse_errors:
        result["notes"] = [
            "No fp-lib-table or sym-lib-table found in the project directory or ~/.config/kicad/*/."
        ]
    return result


# ---------------------------------------------------------------------------
# Board file structural validation
# ---------------------------------------------------------------------------


def _net_ref(node: Any) -> Tuple[Optional[int], Optional[str]]:
    """Return ``(code, name)`` from a ``(net N "name")`` or ``(net "name")`` child."""
    net_node = q.child(node, "net")
    if not isinstance(net_node, list) or len(net_node) < 2:
        return None, None
    first = net_node[1]
    code = _int_code(first)
    if code is not None:
        name = ""
        for item in reversed(net_node[2:]):
            if isinstance(item, str):
                name = str(item)
                break
        return code, name
    if isinstance(first, str):
        return None, str(first)
    return None, None


def _layer_declared(name: str, declared: List[str]) -> bool:
    if not name:
        return False
    if "*" in name:
        return any(fnmatch.fnmatchcase(layer, name) for layer in declared)
    return name in declared


def validate_board_file(board_path: Path) -> Dict[str, Any]:
    """Structural validation of a saved ``.kicad_pcb`` S-expression."""
    coverage = _coverage(
        "S-expression structural validation of a saved .kicad_pcb only; no DRC, no clearance/geometry checks.",
        checks=(
            "required top-level forms (kicad_pcb/version/layers/setup), layer names against the "
            "layers table, segment widths and finite endpoints, via sizes/drill/layer pairs, "
            "zone layers, footprint Reference presence/uniqueness, pad/segment/via/zone net "
            'codes against top-level (net N "name") declarations, and finite coordinates.'
        ),
        note=(
            "Wildcard layer names (e.g. *.Cu) are accepted when they match a declared layer. "
            'Numeric net codes must appear in a top-level net declaration; name-only (net "X") '
            "references are checked against declared net names. Heuristics such as the via "
            "annular-ring warning (<0.1 mm) are warnings, not DRC replacements."
        ),
    )
    try:
        board = q.parse_sexp(board_path)
    except Exception as exc:  # noqa: BLE001
        return {
            "success": False,
            "message": f"Could not read or parse board file {board_path}: {exc}",
            "coverage": {**coverage, "error": str(exc)},
        }

    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    def err(kind: str, detail: str, **extra: Any) -> None:
        errors.append({"kind": kind, "severity": "error", "detail": detail, **extra})

    def warn(kind: str, detail: str, **extra: Any) -> None:
        warnings.append({"kind": kind, "severity": "warning", "detail": detail, **extra})

    root = q.head(board)
    if root != "kicad_pcb":
        err(
            "wrong_root",
            f"Root element is ({root or '?'} ...), expected (kicad_pcb ...).",
            found=root,
        )

    for form in ("version", "layers", "setup"):
        if q.child(board, form) is None:
            err(
                "missing_required_form", f"Missing required top-level ({form} ...) form.", form=form
            )

    layer_records = _layers_table(board)
    declared_layers = [record["name"] for record in layer_records]
    declared_copper = {name for name in declared_layers if name.endswith(".Cu")}

    net_declarations = q.top_level(board, "net")
    net_codes: set = set()
    net_names: set = set()
    for node in net_declarations:
        if len(node) < 2:
            continue
        code = _int_code(node[1])
        if code is not None:
            net_codes.add(code)
            if len(node) > 2 and isinstance(node[2], str) and node[2]:
                net_names.add(str(node[2]))
        elif isinstance(node[1], str):
            net_names.add(str(node[1]))

    def check_net(node: Any, context: str, **extra: Any) -> None:
        code, name = _net_ref(node)
        if code is not None:
            if code not in net_codes:
                err(
                    "unknown_net_code",
                    f"{context} references net code {code} ({name!r}) which is not declared in a "
                    'top-level (net N "name") entry.',
                    context=context,
                    net_code=code,
                    net_name=name,
                    **extra,
                )
        elif name is not None:
            if name and name not in net_names:
                err(
                    "unknown_net_name",
                    f"{context} references net {name!r} which is not declared in a top-level net entry.",
                    context=context,
                    net_name=name,
                    **extra,
                )

    def check_layer(name: str, context: str, **extra: Any) -> None:
        if not _layer_declared(name, declared_layers):
            err(
                "unknown_layer",
                f"{context} uses layer {name!r} which is not declared in the (layers ...) table.",
                context=context,
                layer=name,
                **extra,
            )

    def check_point(node: Any, field_name: str, context: str, **extra: Any) -> None:
        value = q.coords(node, field_name)
        if value is None or len(value) < 2 or not all(math.isfinite(v) for v in value[:2]):
            err(
                "invalid_coordinate",
                f"{context} has a missing or non-finite ({field_name} x y) coordinate.",
                context=context,
                field=field_name,
                **extra,
            )

    segments = q.top_level(board, "segment")
    for index, seg in enumerate(segments):
        context = f"segment[{index}]"
        layer = _text(q.atom(seg, "layer", 1))
        check_layer(layer, context, index=index)
        width_raw = q.atom(seg, "width", 1)
        width = _num(width_raw)
        if width is None or not math.isfinite(width) or width <= 0:
            err(
                "invalid_width",
                f"{context} width {_text(width_raw) or '(missing)'!r} must be a finite number > 0.",
                context=context,
                index=index,
                width=_text(width_raw) or None,
            )
        for field_name in ("start", "end"):
            check_point(seg, field_name, context, index=index)
        check_net(seg, context, index=index)

    vias = q.top_level(board, "via")
    for index, via in enumerate(vias):
        context = f"via[{index}]"
        size_raw = q.atom(via, "size", 1)
        drill_raw = q.atom(via, "drill", 1)
        size = _num(size_raw)
        drill = _num(drill_raw)
        if size is None or not math.isfinite(size) or size <= 0:
            err(
                "invalid_via_size",
                f"{context} size {_text(size_raw) or '(missing)'!r} must be finite and > 0.",
                context=context,
                index=index,
                field="size",
            )
        if drill is None or not math.isfinite(drill) or drill <= 0:
            err(
                "invalid_via_size",
                f"{context} drill {_text(drill_raw) or '(missing)'!r} must be finite and > 0.",
                context=context,
                index=index,
                field="drill",
            )
        if (
            size is not None
            and drill is not None
            and math.isfinite(size)
            and math.isfinite(drill)
            and size > 0
            and drill > 0
        ):
            if drill > size:
                err(
                    "via_drill_exceeds_size",
                    f"{context} drill {drill} mm exceeds size {size} mm.",
                    context=context,
                    index=index,
                    size_mm=size,
                    drill_mm=drill,
                )
            else:
                annular_ring = (size - drill) / 2.0
                if annular_ring < 0.1 - 1e-9:
                    warn(
                        "thin_annular_ring",
                        f"{context} annular ring is {round(annular_ring, 4)} mm "
                        f"(size {size} mm, drill {drill} mm); < 0.1 mm is a common minimum.",
                        context=context,
                        index=index,
                        annular_ring_mm=round(annular_ring, 4),
                        size_mm=size,
                        drill_mm=drill,
                    )

        layers_node = q.child(via, "layers")
        via_layers: List[str] = []
        if isinstance(layers_node, list):
            via_layers = [str(item) for item in layers_node[1:] if isinstance(item, str)]
        layer_node = q.child(via, "layer")
        if isinstance(layer_node, list):
            via_layers.extend(str(item) for item in layer_node[1:] if isinstance(item, str))
        if len(via_layers) < 2:
            err(
                "via_layer_pair",
                f"{context} must declare a top/bottom layer pair; found {via_layers}.",
                context=context,
                index=index,
                layers=via_layers,
            )
        for layer_name in via_layers:
            check_layer(layer_name, context, index=index)
            if layer_name in declared_layers and layer_name not in declared_copper:
                err(
                    "via_layer_not_copper",
                    f"{context} layer {layer_name!r} is declared but is not a copper layer.",
                    context=context,
                    index=index,
                    layer=layer_name,
                )
        check_point(via, "at", context, index=index)
        check_net(via, context, index=index)

    zones = q.top_level(board, "zone")
    for index, zone in enumerate(zones):
        context = f"zone[{index}]"
        zone_layers: List[str] = []
        layers_node = q.child(zone, "layers")
        if isinstance(layers_node, list):
            zone_layers.extend(str(item) for item in layers_node[1:] if isinstance(item, str))
        layer_node = q.child(zone, "layer")
        if isinstance(layer_node, list):
            zone_layers.extend(str(item) for item in layer_node[1:] if isinstance(item, str))
        if not zone_layers:
            err(
                "zone_missing_layer",
                f"{context} declares no layer/layers.",
                context=context,
                index=index,
            )
        for layer_name in zone_layers:
            check_layer(layer_name, context, index=index)
        for poly_node in list(q.children(zone, "polygon")) + list(
            q.children(zone, "filled_polygon")
        ):
            pts = q.child(poly_node, "pts")
            for xy in q.children(pts or [], "xy"):
                if len(xy) >= 3:
                    x, y = _num(xy[1]), _num(xy[2])
                    if x is None or y is None or not math.isfinite(x) or not math.isfinite(y):
                        err(
                            "invalid_coordinate",
                            f"{context} polygon has a non-finite (xy x y) point.",
                            context=context,
                            index=index,
                            field="polygon",
                        )
                        break
        check_net(zone, context, index=index)

    footprints = q.top_level(board, "footprint")
    references: Dict[str, int] = {}
    pad_count = 0
    for index, fp in enumerate(footprints):
        context = f"footprint[{index}]"
        reference = q.prop(fp, "Reference")
        if not reference:
            for fp_text in q.children(fp, "fp_text"):
                if len(fp_text) > 2 and str(fp_text[1]) == "reference" and str(fp_text[2]):
                    reference = str(fp_text[2])
                    break
        if reference:
            references[reference] = references.get(reference, 0) + 1
        else:
            err(
                "missing_reference",
                f"{context} has no Reference property.",
                context=context,
                index=index,
                lib_id=str(fp[1]) if len(fp) > 1 and isinstance(fp[1], str) else "",
            )
        if q.child(fp, "at") is not None:
            check_point(fp, "at", context, index=index, reference=reference or "")
        pads = q.children(fp, "pad")
        pad_count += len(pads)
        for pad_index, pad in enumerate(pads):
            pad_number = str(pad[1]) if len(pad) > 1 else ""
            check_net(
                pad,
                f"pad[{pad_number}]",
                item="pad",
                footprint_index=index,
                pad_index=pad_index,
                reference=reference or "",
                pad=pad_number,
            )

    for reference, count in sorted(references.items()):
        if count > 1:
            err(
                "duplicate_reference",
                f"Reference {reference!r} appears on {count} footprints.",
                reference=reference,
                count=count,
            )

    return {
        "success": True,
        "path": str(board_path),
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "declared_layers": declared_layers,
        "counts": {
            "footprints": len(footprints),
            "pads": pad_count,
            "segments": len(segments),
            "vias": len(vias),
            "zones": len(zones),
            "nets": len(net_declarations),
        },
        "coverage": coverage,
    }
