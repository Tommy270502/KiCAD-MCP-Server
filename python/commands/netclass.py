"""Project net-class management and coverage audit (pure JSON / S-expr logic).

KiCad 7+ keeps net-class *definitions* in ``<project>.kicad_pro``
(``net_settings.classes``) and durable membership patterns in
``net_settings.netclass_patterns`` (a list of ``{netclass, pattern}`` dicts).
``netclass_assignments`` is derived by KiCad and can be rewritten by a
schematic sync, so this module never treats it as the durable membership store.
Edits here are direct, atomic JSON read-modify-write operations on the
``.kicad_pro`` file: the pcbnew project model can revert file edits made behind
its back, and the design files (``.kicad_pcb`` / ``.kicad_sch``) are never
touched.

The MCP handlers live in :mod:`commands.netclass_handlers`.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import math
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.project_netclasses import netclass_pattern_for_net

logger = logging.getLogger("kicad_interface")

# Request property names -> .kicad_pro net_settings.classes field names.
# Mirrors routing.py's _NETCLASS_NUMERIC_FIELDS / project_netclasses._NETCLASS_MM_SETTERS.
_MM_PROPERTY_FIELDS: Dict[str, str] = {
    "clearanceMm": "clearance",
    "trackWidthMm": "track_width",
    "viaDiameterMm": "via_diameter",
    "viaDrillMm": "via_drill",
    "microviaDiameterMm": "microvia_diameter",
    "microviaDrillMm": "microvia_drill",
    "diffPairWidthMm": "diff_pair_width",
    "diffPairGapMm": "diff_pair_gap",
}
_ALLOWED_PROPERTIES = sorted([*_MM_PROPERTY_FIELDS, "priority"])
_NAME_RE = re.compile(r"^[A-Za-z0-9_.+\-]+$")

# Caps on lists returned in audit output (counts are always exact).
_MAX_UNASSIGNED_NETS = 50
_MAX_CLASS_NETS = 100
_MAX_MULTI_MATCH_NETS = 100

_READ_COVERAGE_NOTE = (
    "Read from the .kicad_pro JSON only (net_settings.classes and "
    "netclass_patterns); no .kicad_pcb or DRC parsing. netclass_assignments is "
    "derived by KiCad and is not the durable membership list; pattern order "
    "matters (the audit resolves the first matching pattern)."
)

_PATTERN_COVERAGE_NOTE = (
    "netclass_patterns is the durable membership list; pattern order matters to "
    "KiCad, so new patterns are appended at the end. No .kicad_pcb or DRC "
    "parsing. An exact duplicate pattern assigned to another class is rejected."
)


def _failure(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


# ---------------------------------------------------------------------------
# Project path / JSON I/O
# ---------------------------------------------------------------------------


def resolve_project_file(project_path: Any) -> Path:
    """Resolve a project directory or ``.kicad_pro`` path to the project file.

    Raises ``ValueError`` with a clear message when the path is missing, is
    neither a directory nor a ``.kicad_pro`` file, or a directory contains no
    unambiguous project file.
    """
    if not isinstance(project_path, (str, os.PathLike)):
        raise ValueError("projectPath is required (project directory or .kicad_pro file)")
    raw = str(project_path).strip()
    if not raw:
        raise ValueError("projectPath is required (project directory or .kicad_pro file)")
    path = Path(raw).expanduser()
    if not path.exists():
        raise ValueError(f"Project path does not exist: {path}")
    if path.is_file():
        if path.suffix.lower() != ".kicad_pro":
            raise ValueError(f"Project path must be a .kicad_pro file or a directory: {path}")
        return path
    if not path.is_dir():
        raise ValueError(f"Project path is not a file or directory: {path}")

    preferred = path / f"{path.name}.kicad_pro"
    if preferred.is_file():
        return preferred
    candidates = sorted(p for p in path.glob("*.kicad_pro") if p.is_file())
    if not candidates:
        raise ValueError(f"No .kicad_pro file found in project directory: {path}")
    if len(candidates) == 1:
        return candidates[0]
    names = ", ".join(p.name for p in candidates)
    raise ValueError(
        f"Multiple .kicad_pro files found in {path} ({names}); pass the "
        ".kicad_pro file explicitly"
    )


def _read_project_json(pro_path: Path) -> Dict[str, Any]:
    try:
        with pro_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Project file {pro_path} is not valid JSON: {exc}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Cannot read project file {pro_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Project file {pro_path} must contain a JSON object")
    return data


def _atomic_write_json(pro_path: Path, data: Dict[str, Any]) -> None:
    directory = str(pro_path.parent) or "."
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".netclass-", suffix=".kicad_pro")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        try:
            os.chmod(tmp_path, stat.S_IMODE(os.stat(pro_path).st_mode))
        except OSError:
            pass
        os.replace(tmp_path, str(pro_path))
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _load_for_read(project_path: Any) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    try:
        pro_path = resolve_project_file(project_path)
        data = _read_project_json(pro_path)
    except ValueError as exc:
        return None, None, _failure(str(exc))
    return pro_path, data, None


# ---------------------------------------------------------------------------
# Shared extractors
# ---------------------------------------------------------------------------


def _valid_patterns(raw_patterns: Any) -> List[Dict[str, str]]:
    """Valid ``{netclass, pattern}`` entries from a raw pattern list, in order."""
    out: List[Dict[str, str]] = []
    if not isinstance(raw_patterns, list):
        return out
    for entry in raw_patterns:
        if not isinstance(entry, dict):
            continue
        pattern = entry.get("pattern")
        netclass = entry.get("netclass")
        if isinstance(pattern, str) and pattern and isinstance(netclass, str) and netclass:
            out.append({"netclass": netclass, "pattern": pattern})
    return out


def _class_defs(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    ns = data.get("net_settings")
    if not isinstance(ns, dict):
        return []
    raw = ns.get("classes")
    if not isinstance(raw, list):
        return []
    return [
        cls
        for cls in raw
        if isinstance(cls, dict) and isinstance(cls.get("name"), str) and cls.get("name")
    ]


def _assignments(data: Dict[str, Any]) -> Dict[str, List[str]]:
    ns = data.get("net_settings")
    assignments: Dict[str, List[str]] = {}
    if not isinstance(ns, dict):
        return assignments
    raw = ns.get("netclass_assignments")
    if not isinstance(raw, dict):
        return assignments
    for net, value in raw.items():
        if isinstance(value, str):
            names = [value] if value else []
        elif isinstance(value, (list, tuple)):
            names = [v for v in value if isinstance(v, str) and v]
        else:
            continue
        if names:
            assignments[str(net)] = names
    return assignments


def _read_coverage(pro_path: Path, notes: List[str]) -> Dict[str, Any]:
    coverage: Dict[str, Any] = {
        "source": "project-json",
        "projectFile": str(pro_path),
        "boardParsed": False,
        "drcParsed": False,
        "note": _READ_COVERAGE_NOTE,
    }
    if notes:
        coverage["notes"] = list(notes)
    return coverage


def _pattern_coverage(pro_path: Path) -> Dict[str, Any]:
    return {
        "source": "project-json",
        "projectFile": str(pro_path),
        "boardParsed": False,
        "drcParsed": False,
        "patternOrderMatters": True,
        "note": _PATTERN_COVERAGE_NOTE,
    }


# ---------------------------------------------------------------------------
# list_netclasses
# ---------------------------------------------------------------------------


def list_netclasses(project_path: Any) -> Dict[str, Any]:
    """Read classes and patterns from ``.kicad_pro`` (read-only).

    Missing or malformed ``net_settings`` / ``classes`` / ``patterns`` produce
    empty lists plus a note instead of an error. Unparseable project JSON is
    reported as a failed result and the file is never modified.
    """
    pro_path, data, error = _load_for_read(project_path)
    if error:
        return error

    notes: List[str] = []
    classes: List[Dict[str, Any]] = []
    patterns: List[Dict[str, str]] = []
    ns = data.get("net_settings")

    if not isinstance(ns, dict):
        notes.append(
            "net_settings is missing or not an object; returning empty classes and patterns."
        )
    else:
        raw_classes = ns.get("classes")
        if raw_classes is None:
            notes.append("net_settings.classes is missing; returning an empty class list.")
        elif not isinstance(raw_classes, list):
            notes.append("net_settings.classes is not a list; returning an empty class list.")
        else:
            ignored_classes = 0
            for cls in raw_classes:
                if isinstance(cls, dict) and isinstance(cls.get("name"), str) and cls.get("name"):
                    entry = dict(cls)
                    entry["is_default"] = entry["name"] == "Default"
                    classes.append(entry)
                else:
                    ignored_classes += 1
            if ignored_classes:
                notes.append(f"Ignored {ignored_classes} malformed class entr(ies).")

        raw_patterns = ns.get("netclass_patterns")
        if raw_patterns is None:
            notes.append("net_settings.netclass_patterns is missing; returning an empty list.")
        elif not isinstance(raw_patterns, list):
            notes.append("net_settings.netclass_patterns is not a list; returning an empty list.")
        else:
            patterns = _valid_patterns(raw_patterns)
            ignored_patterns = len(raw_patterns) - len(patterns)
            if ignored_patterns:
                notes.append(f"Ignored {ignored_patterns} malformed pattern entr(ies).")

    result: Dict[str, Any] = {
        "success": True,
        "projectFile": str(pro_path),
        "path": str(pro_path),
        "classes": classes,
        "patterns": patterns,
        "coverage": _read_coverage(pro_path, notes),
    }
    if notes:
        result["note"] = " ".join(notes)
    return result


# ---------------------------------------------------------------------------
# set_netclass
# ---------------------------------------------------------------------------


def _validate_class_name(name: Any) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(name, str) or not name.strip():
        return None, "Netclass name must be a non-empty string"
    if not _NAME_RE.fullmatch(name):
        return None, (
            "Netclass name may contain only letters, digits, underscore, hyphen, "
            f"dot and plus (got {name!r})"
        )
    return name, None


def _validate_properties(properties: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if not isinstance(properties, dict):
        return None, "properties must be an object"
    mapped: Dict[str, Any] = {}
    for key, value in properties.items():
        if key == "priority":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None, f"property 'priority' must be an integer >= 0 (got {value!r})"
            mapped["priority"] = value
        elif key in _MM_PROPERTY_FIELDS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None, f"property '{key}' must be a finite number > 0 (got {value!r})"
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError):
                return None, f"property '{key}' must be a finite number > 0 (got {value!r})"
            if not math.isfinite(number) or number <= 0:
                return None, f"property '{key}' must be a finite number > 0 (got {value!r})"
            mapped[_MM_PROPERTY_FIELDS[key]] = number
        else:
            allowed = ", ".join(_ALLOWED_PROPERTIES)
            return None, f"Unknown netclass property '{key}'. Allowed: {allowed}"
    return mapped, None


def set_netclass(project_path: Any, name: Any, properties: Any) -> Dict[str, Any]:
    """Create or update a netclass definition in ``.kicad_pro``.

    Only the provided mapped snake_case fields are written. An existing class
    keeps every unspecified field untouched; a new class is appended as
    ``{name, ...provided fields}`` (no fabricated colors/defaults — KiCad fills
    them on load). Refuses to write when the project JSON is unparseable.
    """
    valid_name, name_error = _validate_class_name(name)
    if name_error:
        return _failure(name_error)
    mapped, prop_error = _validate_properties(properties)
    if prop_error:
        return _failure(prop_error)

    pro_path, data, error = _load_for_read(project_path)
    if error:
        return error

    ns = data.get("net_settings")
    if ns is None:
        ns = {}
        data["net_settings"] = ns
    elif not isinstance(ns, dict):
        return _failure(f"Project {pro_path} has a non-object net_settings value")

    classes = ns.get("classes")
    if classes is None:
        classes = []
        ns["classes"] = classes
    elif not isinstance(classes, list):
        return _failure(f"Project {pro_path} has a non-list net_settings.classes value")

    existing = next(
        (
            cls
            for cls in classes
            if isinstance(cls, dict) and cls.get("name") == valid_name
        ),
        None,
    )
    created = existing is None
    changed = False
    if created:
        cls: Dict[str, Any] = {"name": valid_name}
        for key, value in mapped.items():
            cls[key] = value
        classes.append(cls)
        changed = True
    else:
        cls = existing
        for key, value in mapped.items():
            if cls.get(key) != value:
                cls[key] = value
                changed = True

    if changed:
        try:
            _atomic_write_json(pro_path, data)
        except Exception as exc:  # noqa: BLE001 - surface write errors as a failed result
            return _failure(f"Failed to write project file {pro_path}: {exc}")

    if created:
        message = f"Created netclass '{valid_name}' in {pro_path}"
    elif changed:
        message = f"Updated netclass '{valid_name}' in {pro_path}"
    else:
        message = f"Netclass '{valid_name}' already has the requested values in {pro_path}"

    return {
        "success": True,
        "message": message,
        "class": dict(cls),
        "created": created,
        "updated": not created,
        "changed": changed,
        "projectFile": str(pro_path),
        "path": str(pro_path),
    }


# ---------------------------------------------------------------------------
# set_netclass_pattern
# ---------------------------------------------------------------------------


def _validate_pattern(pattern: Any) -> Optional[str]:
    if not isinstance(pattern, str) or not pattern.strip():
        return "pattern must be a non-empty string"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in pattern):
        return "pattern must not contain newline or control characters"
    return None


def set_netclass_pattern(
    project_path: Any, net_class: Any, pattern: Any, remove: bool = False
) -> Dict[str, Any]:
    """Add or remove an exact ``{netclass, pattern}`` pair in the project file.

    Add semantics:
      * netClass must exist in ``net_settings.classes``;
      * an exact duplicate already assigned to the SAME class is an idempotent
        success (``unchanged: true``, no write);
      * an exact duplicate assigned to a DIFFERENT class fails with a conflict
        (remove it first);
      * new entries append at the end — pattern order matters to KiCad.

    Remove semantics (chosen explicitly):
      * remove all matching ``{netclass, pattern}`` pairs; removal does NOT
        require the netclass to still exist, so stale patterns can be cleaned;
      * a missing pair returns ``success: false`` with ``removed: 0`` and a clear
        message (and never writes the file).

    Refuses to write when the project JSON is unparseable.
    """
    valid_class, class_error = _validate_class_name(net_class)
    if class_error:
        return _failure(class_error.replace("Netclass name", "netClass"))
    pattern_error = _validate_pattern(pattern)
    if pattern_error:
        return _failure(pattern_error)

    pro_path, data, error = _load_for_read(project_path)
    if error:
        return error

    ns = data.get("net_settings")
    is_remove = bool(remove)

    if not is_remove:
        if not isinstance(ns, dict):
            return _failure(
                f"Netclass '{valid_class}' is not defined in {pro_path} "
                "(project has no net_settings object)"
            )
        raw_classes = ns.get("classes")
        if raw_classes is not None and not isinstance(raw_classes, list):
            return _failure(f"Project {pro_path} has a non-list net_settings.classes value")
        defined_classes = [
            cls.get("name")
            for cls in (raw_classes or [])
            if isinstance(cls, dict) and isinstance(cls.get("name"), str) and cls.get("name")
        ]
        if valid_class not in defined_classes:
            return _failure(
                f"Netclass '{valid_class}' is not defined in {pro_path}. "
                "Create it first with set_netclass.",
                netClass=valid_class,
                definedClasses=defined_classes,
            )

    if not isinstance(ns, dict):
        if is_remove:
            return _failure(
                f"Pattern {pattern!r} is not assigned to netclass '{valid_class}' "
                f"in {pro_path}",
                removed=0,
                unchanged=True,
                changed=False,
                patterns=[],
                coverage=_pattern_coverage(pro_path),
            )
        return _failure(f"Project {pro_path} has no net_settings object")

    raw_patterns = ns.get("netclass_patterns")
    if raw_patterns is None:
        raw_list: List[Any] = []
    elif isinstance(raw_patterns, list):
        raw_list = raw_patterns
    else:
        return _failure(f"Project {pro_path} has a non-list net_settings.netclass_patterns value")

    if is_remove:
        matching = [
            idx
            for idx, entry in enumerate(raw_list)
            if isinstance(entry, dict)
            and entry.get("netclass") == valid_class
            and entry.get("pattern") == pattern
        ]
        if not matching:
            return _failure(
                f"Pattern {pattern!r} is not assigned to netclass '{valid_class}' in {pro_path}",
                removed=0,
                unchanged=True,
                changed=False,
                netClass=valid_class,
                pattern=pattern,
                patterns=_valid_patterns(raw_list),
                coverage=_pattern_coverage(pro_path),
                projectFile=str(pro_path),
                path=str(pro_path),
            )
        new_list = [entry for idx, entry in enumerate(raw_list) if idx not in matching]
        ns["netclass_patterns"] = new_list
        try:
            _atomic_write_json(pro_path, data)
        except Exception as exc:  # noqa: BLE001
            return _failure(f"Failed to write project file {pro_path}: {exc}")
        after = _valid_patterns(new_list)
        return {
            "success": True,
            "message": (
                f"Removed {len(matching)} pattern assignment(s) {pattern!r} from "
                f"netclass '{valid_class}' in {pro_path}"
            ),
            "action": "removed",
            "netClass": valid_class,
            "pattern": pattern,
            "removed": len(matching),
            "added": False,
            "unchanged": False,
            "changed": True,
            "patterns": after,
            "coverage": _pattern_coverage(pro_path),
            "projectFile": str(pro_path),
            "path": str(pro_path),
        }

    # Add path: check exact duplicates (same class -> idempotent; other class -> conflict).
    same_class = False
    conflicts: List[Any] = []
    for entry in raw_list:
        if isinstance(entry, dict) and entry.get("pattern") == pattern:
            existing_class = entry.get("netclass")
            if existing_class == valid_class:
                same_class = True
            else:
                conflicts.append(existing_class)

    if conflicts:
        existing = conflicts[0]
        return _failure(
            f"Pattern {pattern!r} is already assigned to netclass {existing!r}; "
            f"remove it before assigning it to '{valid_class}'",
            conflict=True,
            existingNetclass=existing,
            conflictingNetclasses=conflicts,
            netClass=valid_class,
            pattern=pattern,
            patterns=_valid_patterns(raw_list),
            coverage=_pattern_coverage(pro_path),
            projectFile=str(pro_path),
            path=str(pro_path),
        )

    if same_class:
        return {
            "success": True,
            "message": (
                f"Pattern {pattern!r} is already assigned to netclass "
                f"'{valid_class}' in {pro_path}"
            ),
            "action": "unchanged",
            "netClass": valid_class,
            "pattern": pattern,
            "added": False,
            "removed": 0,
            "unchanged": True,
            "changed": False,
            "patterns": _valid_patterns(raw_list),
            "coverage": _pattern_coverage(pro_path),
            "projectFile": str(pro_path),
            "path": str(pro_path),
        }

    raw_list.append({"netclass": valid_class, "pattern": pattern})
    ns["netclass_patterns"] = raw_list
    try:
        _atomic_write_json(pro_path, data)
    except Exception as exc:  # noqa: BLE001
        return _failure(f"Failed to write project file {pro_path}: {exc}")

    return {
        "success": True,
        "message": (
            f"Added pattern {pattern!r} -> netclass '{valid_class}' at the end of "
            f"netclass_patterns in {pro_path}"
        ),
        "action": "added",
        "netClass": valid_class,
        "pattern": pattern,
        "added": True,
        "removed": 0,
        "unchanged": False,
        "changed": True,
        "patterns": _valid_patterns(raw_list),
        "coverage": _pattern_coverage(pro_path),
        "projectFile": str(pro_path),
        "path": str(pro_path),
    }


# ---------------------------------------------------------------------------
# audit_netclass_coverage
# ---------------------------------------------------------------------------


def _pattern_matches(pattern: str, net: str) -> bool:
    """Approximate KiCad's netclass matcher: anchored glob OR anchored regex.

    KiCad compiles every netclass pattern as an anchored regular expression and
    beside it as an anchored wildcard; a net matches when either does (see
    utils/project_netclasses.netclass_pattern_for_net). This uses
    ``fnmatchcase`` for ``*``/``?`` glob matching plus ``re.fullmatch`` so both
    plain patterns and escaped exact-name patterns (``HV\\+``) work.
    """
    try:
        if fnmatch.fnmatchcase(net, pattern):
            return True
    except Exception:  # noqa: BLE001 - malformed glob falls through to regex
        pass
    try:
        if re.fullmatch(pattern, net):
            return True
    except re.error:
        pass
    return False


def _parse_board_nets(board_path: Any) -> Tuple[Optional[List[str]], Optional[str]]:
    if not isinstance(board_path, (str, os.PathLike)):
        return None, "boardPath must be a non-empty path string"
    raw = str(board_path).strip()
    if not raw:
        return None, "boardPath must be a non-empty path string"
    path = Path(raw).expanduser()
    if not path.exists():
        return None, f"Board file not found: {path}"
    if not path.is_file():
        return None, f"Board path is not a file: {path}"
    try:
        from commands import quality as q  # imported lazily to keep pure tests light

        board = q.parse_sexp(path)
    except Exception as exc:  # noqa: BLE001 - surface any parse/import failure
        return None, f"Cannot parse board file {path}: {exc}"
    try:
        if not isinstance(board, list) or q.head(board) != "kicad_pcb":
            return None, f"Board file {path} is not a kicad_pcb S-expression"
        nets = set()
        for net_node in q.top_level(board, "net"):
            if not isinstance(net_node, list):
                continue
            for item in reversed(net_node[1:]):
                if isinstance(item, str):
                    if item:
                        nets.add(item)
                    break
        for footprint in q.top_level(board, "footprint"):
            for pad in q.children(footprint, "pad"):
                name = q.net_name(pad)
                if name:
                    nets.add(name)
    except Exception as exc:  # noqa: BLE001
        return None, f"Cannot extract nets from board file {path}: {exc}"
    return sorted(nets), None


def _audit_failure_extra(
    pro_path: Optional[Path],
) -> Dict[str, Any]:
    return {"projectFile": str(pro_path)} if pro_path else {}


def audit_netclass_coverage(project_path: Any, board_path: Any = None) -> Dict[str, Any]:
    """Read-only coverage audit of project netclasses against nets.

    Resolution assumptions (also returned in ``coverage``):
      * explicit ``netclass_patterns`` are evaluated in listed order; the first
        matching pattern wins;
      * ``netclass_assignments`` entries are appended afterwards as exact-name
        patterns (via ``netclass_pattern_for_net``), matching how
        ``apply_net_classes_to_board`` pushes assignments;
      * nets matching nothing fall back to ``Default``.

    Unassigned nets are reported but are not by themselves an issue (Default is
    the fallback class). If ``boardPath`` is supplied but unreadable, the board
    step is reported not-run and the verdict is ``INCOMPLETE``.
    """
    pro_path, data, error = _load_for_read(project_path)
    if error:
        return error

    class_defs = _class_defs(data)
    class_names: List[str] = []
    seen_classes = set()
    for cls in class_defs:
        name = cls["name"]
        if name not in seen_classes:
            seen_classes.add(name)
            class_names.append(name)
    class_name_set = set(class_names)

    ns = data.get("net_settings")
    raw_patterns = ns.get("netclass_patterns") if isinstance(ns, dict) else None
    patterns = _valid_patterns(raw_patterns)
    ignored_patterns = len(raw_patterns) - len(patterns) if isinstance(raw_patterns, list) else 0
    assignments = _assignments(data)

    rules: List[Dict[str, str]] = []
    for entry in patterns:
        rules.append(
            {"netclass": entry["netclass"], "pattern": entry["pattern"], "source": "netclass_patterns"}
        )
    for net, assigned_classes in assignments.items():
        exact_pattern = netclass_pattern_for_net(net)
        for cls_name in assigned_classes:
            rules.append(
                {
                    "netclass": cls_name,
                    "pattern": exact_pattern,
                    "source": "netclass_assignments",
                    "net": net,
                }
            )

    board_requested = board_path is not None and str(board_path).strip() != ""
    board_parsed = False
    board_error: Optional[str] = None
    if board_requested:
        board_nets, board_error = _parse_board_nets(board_path)
        if board_error is None and board_nets is not None:
            board_parsed = True
            nets = board_nets
            net_source = "board top-level net declarations + footprint pad nets"
            board_step = "parsed"
        else:
            nets = sorted(assignments.keys())
            net_source = "project netclass_assignments keys only (board unreadable)"
            board_step = f"not-run ({board_error})"
    else:
        nets = sorted(assignments.keys())
        net_source = "project netclass_assignments keys only (boardPath not provided)"
        board_step = "not-run (no boardPath)"

    per_class: Dict[str, Dict[str, Any]] = {}
    class_nets: Dict[str, List[str]] = {}
    for name in class_names:
        per_class[name] = {
            "defined": True,
            "count": 0,
            "nets": [],
            "truncated": False,
            "patternCount": sum(1 for entry in patterns if entry["netclass"] == name),
            "assignmentCount": sum(1 for names in assignments.values() if name in names),
        }
        class_nets[name] = []

    unassigned_nets: List[str] = []
    multi_match: List[Dict[str, Any]] = []
    for net in nets:
        matches = [
            {
                "pattern": rule["pattern"],
                "netclass": rule["netclass"],
                "source": rule["source"],
            }
            for rule in rules
            if _pattern_matches(rule["pattern"], net)
        ]
        if matches:
            winner = matches[0]["netclass"]
        else:
            winner = "Default"
            unassigned_nets.append(net)
        if winner not in per_class:
            per_class[winner] = {
                "defined": False,
                "count": 0,
                "nets": [],
                "truncated": False,
                "patternCount": 0,
                "assignmentCount": 0,
            }
            class_nets[winner] = []
        class_nets[winner].append(net)
        if len(matches) > 1:
            multi_match.append(
                {
                    "net": net,
                    "winner": winner,
                    "matches": matches,
                    "distinctClasses": len({m["netclass"] for m in matches}) > 1,
                }
            )

    for name, net_list in class_nets.items():
        entry = per_class[name]
        entry["count"] = len(net_list)
        entry["nets"] = net_list[:_MAX_CLASS_NETS]
        entry["truncated"] = len(net_list) > _MAX_CLASS_NETS

    orphan_patterns = [
        {"netclass": entry["netclass"], "pattern": entry["pattern"]}
        for entry in patterns
        if not any(_pattern_matches(entry["pattern"], net) for net in nets)
    ]

    classes_without_rules = [
        name
        for name in class_names
        if name != "Default"
        and per_class[name]["patternCount"] == 0
        and per_class[name]["assignmentCount"] == 0
    ]

    duplicate_groups: Dict[str, List[str]] = {}
    for entry in patterns:
        duplicate_groups.setdefault(entry["pattern"], []).append(entry["netclass"])
    duplicate_patterns: List[Dict[str, Any]] = []
    for pattern_value, assigned_classes in duplicate_groups.items():
        if len(assigned_classes) <= 1:
            continue
        distinct: List[str] = []
        for cls_name in assigned_classes:
            if cls_name not in distinct:
                distinct.append(cls_name)
        duplicate_patterns.append(
            {
                "pattern": pattern_value,
                "netclasses": distinct,
                "entries": len(assigned_classes),
                "acrossClasses": len(distinct) > 1,
            }
        )

    unknown_refs: List[Dict[str, Any]] = []
    seen_unknown = set()
    for rule in rules:
        if rule["netclass"] not in class_name_set:
            key = (rule["netclass"], rule["pattern"], rule["source"])
            if key not in seen_unknown:
                seen_unknown.add(key)
                ref: Dict[str, Any] = {
                    "netclass": rule["netclass"],
                    "pattern": rule["pattern"],
                    "source": rule["source"],
                }
                if "net" in rule:
                    ref["net"] = rule["net"]
                unknown_refs.append(ref)

    issues: List[Dict[str, Any]] = []
    for dup in duplicate_patterns:
        issues.append(
            {
                "type": "duplicate_pattern",
                "pattern": dup["pattern"],
                "netclasses": dup["netclasses"],
                "detail": (
                    f"Exact pattern {dup['pattern']!r} appears {dup['entries']} times "
                    f"across classes {dup['netclasses']}"
                ),
            }
        )
    for name in classes_without_rules:
        issues.append(
            {
                "type": "class_without_membership_rules",
                "netclass": name,
                "detail": (
                    f"Netclass '{name}' has no netclass_patterns entry and no "
                    "netclass_assignments entry"
                ),
            }
        )
    for entry in orphan_patterns:
        issues.append(
            {
                "type": "pattern_matches_no_nets",
                "netclass": entry["netclass"],
                "pattern": entry["pattern"],
                "detail": (
                    f"Pattern {entry['pattern']!r} (class '{entry['netclass']}') matches "
                    f"none of the {len(nets)} net(s) in scope ({net_source})"
                ),
            }
        )
    for item in multi_match:
        if not item["distinctClasses"]:
            continue
        matches_text = ", ".join(
            f"{m['pattern']!r}->{m['netclass']}" for m in item["matches"]
        )
        issues.append(
            {
                "type": "multi_match_net",
                "net": item["net"],
                "winner": item["winner"],
                "matches": item["matches"],
                "detail": (
                    f"Net {item['net']!r} matches multiple patterns ({matches_text}); "
                    f"first-match precedence resolves it to '{item['winner']}'"
                ),
            }
        )
    for ref in unknown_refs:
        issues.append(
            {
                "type": "unknown_class_reference",
                "netclass": ref["netclass"],
                "pattern": ref["pattern"],
                "source": ref["source"],
                "detail": (
                    f"{ref['source']} references undefined netclass '{ref['netclass']}' "
                    f"(pattern {ref['pattern']!r})"
                ),
            }
        )

    if board_requested and not board_parsed:
        verdict = "INCOMPLETE"
    elif issues:
        verdict = "issues"
    else:
        verdict = "ok"

    result: Dict[str, Any] = {
        "success": True,
        "projectFile": str(pro_path),
        "path": str(pro_path),
        "boardPath": str(board_path) if board_requested else None,
        "boardParsed": board_parsed,
        "verdict": verdict,
        "netCount": len(nets),
        "patterns": patterns,
        "perClass": per_class,
        "unassigned": {
            "count": len(unassigned_nets),
            "nets": unassigned_nets[:_MAX_UNASSIGNED_NETS],
            "truncated": len(unassigned_nets) > _MAX_UNASSIGNED_NETS,
            "fallbackClass": "Default",
        },
        "patternsWithNoMatches": orphan_patterns,
        "classesWithoutMembershipRules": classes_without_rules,
        "duplicatePatterns": duplicate_patterns,
        "multiMatchNets": multi_match[:_MAX_MULTI_MATCH_NETS],
        "multiMatchCount": len(multi_match),
        "patternsReferencingUnknownClasses": unknown_refs,
        "issues": issues,
        "coverage": {
            "source": "project-json + board-sexp" if board_parsed else "project-json only",
            "projectFile": str(pro_path),
            "boardPath": str(board_path) if board_requested else None,
            "boardParsed": board_parsed,
            "boardStep": board_step,
            "netSource": net_source,
            "netCount": len(nets),
            "drcParsed": False,
            "ignoredMalformedPatterns": ignored_patterns,
            "resolution": (
                "netclass_patterns are evaluated in listed order (first matching "
                "pattern wins); netclass_assignments are appended after them as "
                "exact-name patterns via netclass_pattern_for_net. Nets matching "
                "no rule fall back to Default."
            ),
            "matching": (
                "KiCad pattern match approximated as case-sensitive anchored "
                "fnmatch glob (*, ?) OR anchored Python regex; invalid regexes "
                "fall back to wildcard matching only."
            ),
            "assumptions": [
                "Pattern order defines precedence; the first matching pattern wins in this audit.",
                "netclass_assignments is derived by KiCad and may be rewritten by schematic sync.",
                "Default is excluded from classesWithoutMembershipRules (it is the fallback class).",
                "Unassigned nets falling to Default are reported but are not an issue by themselves.",
                "KiCad 10 may merge all matching netclasses; multiMatchNets lists every matching pattern.",
            ],
            "limitations": (
                "Parsed from .kicad_pro JSON and board S-expressions only; no "
                "pcbnew, DRC or ERC evaluation."
            ),
        },
    }
    if board_error:
        result["boardError"] = board_error
    return result
