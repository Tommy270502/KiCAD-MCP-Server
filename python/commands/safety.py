"""Project safety policy, snapshot listing/restore helpers and session controls.

Pure, file-based logic for the ``safety`` toolbox (``python/commands/safety.py``)
used by :mod:`commands.safety_handlers` and the central enforcement hook in
``KiCADInterface.handle_command``.

The project policy is a small sidecar at ``<project>/.kicad-mcp/safety.json``:

    {"autoSnapshot": false, "blockWritesWhileLocked": false}

It never touches KiCad design files. A missing or malformed sidecar falls back
to the defaults (malformed JSON additionally reports ``policy_error``) so a bad
file can never crash the server or block work unexpectedly.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

POLICY_DEFAULTS: Dict[str, bool] = {
    "autoSnapshot": False,
    "blockWritesWhileLocked": False,
}

POLICY_COVERAGE = (
    "Policy is read from <project>/.kicad-mcp/safety.json. Missing files use built-in "
    "defaults; malformed files fall back to defaults and report policy_error. The sidecar "
    "carries only autoSnapshot and blockWritesWhileLocked; no design file is read or written. "
    "These controls are enforced in the Python handle_command layer for this server process; "
    "KICAD_MCP_OPERATING_MODE and KICAD_MCP_TOOLBOXES visibility is enforced in the TypeScript "
    "server layer."
)

SNAPSHOT_COVERAGE = (
    "Lists directories directly under <project>/snapshots only, ordered by directory mtime "
    "(newest first). File counts and sizes are recursive inside each returned snapshot. "
    "Snapshots stored elsewhere are not included; an empty or missing snapshots directory is "
    "not an error."
)

# Commands that must never create an automatic pre-mutation snapshot.  Some are
# mutating (restore/undo) but snapshotting before them is circular or pointless;
# the rest are snapshot/read-only helpers.  This preserves the original
# KICAD_MCP_AUTO_SNAPSHOT exclusions and adds the new safety commands.
SNAPSHOT_EXCLUDED: frozenset[str] = frozenset(
    {
        "diff_snapshots",
        "restore_snapshot",
        "snapshot_project",
        "list_snapshots",
        "undo_last_mutation",
        "get_safety_policy",
        "set_safety_policy",
        "get_session_controls",
        # Original env-hook exclusions (also matched by read-only prefixes).
        "list_patterns",
        "get_pattern",
        "check_ltspice",
        "parse_ltspice_raw",
    }
)

# Same read-only prefixes the original KICAD_MCP_AUTO_SNAPSHOT hook used.
READ_ONLY_PREFIXES: Tuple[str, ...] = (
    "get_",
    "list_",
    "search_",
    "check_",
    "validate_",
    "audit_",
    "score_",
    "plan_",
    "measure_",
    "estimate_",
    "calculate_",
    "parse_",
    "is_",
    "find_",
)

# Read-only commands that do not match a prefix.
READ_ONLY_EXACT: frozenset[str] = frozenset(
    {
        "diff_snapshots",
        "list_snapshots",
        "get_safety_policy",
        "get_session_controls",
    }
)

# Sidecar-only writes: they do not touch design files, so they are neither
# auto-snapshotted nor blocked by the lock guard (otherwise a lock file could
# prevent turning blockWritesWhileLocked off).
SIDECAR_ONLY: frozenset[str] = frozenset({"set_safety_policy"})


# ---------------------------------------------------------------------------
# Policy sidecar
# ---------------------------------------------------------------------------


def policy_path(project_dir: Path) -> Path:
    """Path of the project safety sidecar (never a design file)."""
    return Path(project_dir) / ".kicad-mcp" / "safety.json"


def load_policy(project_dir: Optional[Path]) -> Dict[str, Any]:
    """Load ``.kicad-mcp/safety.json`` over defaults; never raises.

    Returns the two policy keys plus ``source`` (sidecar path), ``exists`` and
    ``policy_error`` (``None`` when clean). Malformed JSON or non-object content
    returns defaults with ``policy_error`` set. Known keys with non-boolean
    values keep their default and report the problem in ``policy_error``.
    """
    policy: Dict[str, Any] = dict(POLICY_DEFAULTS)
    if project_dir is None:
        return {**policy, "source": None, "exists": False, "policy_error": None}
    project = Path(project_dir)
    path = policy_path(project)
    exists = path.is_file()
    if not exists:
        return {**policy, "source": str(path), "exists": False, "policy_error": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        return {**policy, "source": str(path), "exists": True, "policy_error": str(exc)}
    if not isinstance(raw, dict):
        return {
            **policy,
            "source": str(path),
            "exists": True,
            "policy_error": "policy is not a JSON object",
        }
    errors: List[str] = []
    for key in POLICY_DEFAULTS:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, bool):
            policy[key] = value
        else:
            errors.append(f"{key} must be a boolean")
    return {
        **policy,
        "source": str(path),
        "exists": True,
        "policy_error": "; ".join(errors) if errors else None,
    }


def validate_policy_update(update: Any) -> Optional[str]:
    """Return a clear error string if ``update`` is invalid, else ``None``.

    Only ``autoSnapshot`` and ``blockWritesWhileLocked`` are accepted, and both
    must be real JSON booleans (not 0/1/strings).
    """
    if not isinstance(update, dict):
        return "update must be a JSON object"
    for key, value in update.items():
        if key not in POLICY_DEFAULTS:
            allowed = ", ".join(sorted(POLICY_DEFAULTS))
            return f"unknown key: {key} (allowed: {allowed})"
        if not isinstance(value, bool):
            return f"{key} must be a boolean"
    return None


def save_policy(project_dir: Path, policy: Dict[str, Any]) -> Path:
    """Write the sidecar atomically (indent=2, sort_keys, trailing newline).

    Only the two known boolean keys are written. Parent directories are created
    as needed; the temporary file lives in the same directory so ``os.replace``
    is atomic on one filesystem.
    """
    target = policy_path(Path(project_dir))
    target.parent.mkdir(parents=True, exist_ok=True)
    clean = {key: bool(policy.get(key, POLICY_DEFAULTS[key])) for key in POLICY_DEFAULTS}
    payload = json.dumps(clean, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".safety-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


# ---------------------------------------------------------------------------
# Project dir resolution and mutation classification
# ---------------------------------------------------------------------------


def resolve_project_dir(
    params: Optional[Dict[str, Any]], board: Any = None
) -> Optional[Path]:
    """Project directory for a command: params first, then the loaded board.

    Order: ``projectPath`` (a directory, or the parent if it names a file),
    dirname of ``boardPath`` / ``schematicPath``, then the directory of the
    currently loaded board (``board.GetFileName()``).
    """
    params = params if isinstance(params, dict) else {}
    project = params.get("projectPath")
    if project:
        path = Path(str(project))
        if path.is_file():
            path = path.parent
        return path
    for key in ("boardPath", "schematicPath"):
        value = params.get(key)
        if value:
            return Path(str(value)).parent
    if board is not None:
        try:
            filename = board.GetFileName()
        except Exception:  # noqa: BLE001 - a broken board can't block policy lookup
            filename = None
        if filename:
            return Path(str(filename)).parent
    return None


def is_mutating_command(command: str, known_mutating: Optional[Iterable[str]] = None) -> bool:
    """Whether a command may write project/design state.

    A command is mutating when it is in the known mutating sets (for policy
    mode: schematic + board + board-without-IPC sets), or when it matches the
    existing heuristic (does not start with a read-only prefix). Snapshot,
    restore and diff commands are excluded from automatic snapshots separately
    via :data:`SNAPSHOT_EXCLUDED`; read-only and sidecar-only writes are never
    classified as design mutations here.
    """
    if command in READ_ONLY_EXACT or command in SIDECAR_ONLY:
        return False
    if command.startswith(READ_ONLY_PREFIXES):
        return False
    if known_mutating is not None and command in set(known_mutating):
        return True
    return True


def should_auto_snapshot(
    command: str,
    policy: Optional[Dict[str, Any]] = None,
    env: Any = None,
    mutating_commands: Optional[Iterable[str]] = None,
) -> bool:
    """Whether to checkpoint before ``command`` under env and/or policy.

    ``env`` is the raw ``KICAD_MCP_AUTO_SNAPSHOT`` value (``"1"`` enables it,
    matching the original hook) or a bool for convenience. Policy mode enables
    it when ``policy["autoSnapshot"]`` is true. Restore/undo/snapshot/diff
    commands and read-only prefixes never trigger a snapshot.
    """
    if command in SNAPSHOT_EXCLUDED:
        return False
    env_enabled = env is True or env == "1"
    policy_enabled = isinstance(policy, dict) and policy.get("autoSnapshot") is True
    if not (env_enabled or policy_enabled):
        return False
    return is_mutating_command(command, mutating_commands)


def locked_refusal(
    command: str,
    project_dir: Optional[Path],
    policy: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return a refusal reply if a lock file blocks ``command``, else ``None``.

    Only refuses when the project policy sets ``blockWritesWhileLocked`` true,
    the command is a design mutation, and at least one ``*.lck`` file exists in
    ``project_dir``.
    """
    if not isinstance(policy, dict) or policy.get("blockWritesWhileLocked") is not True:
        return None
    if project_dir is None:
        return None
    if not is_mutating_command(command):
        return None
    from commands import quality as q

    project = Path(project_dir)
    locks = q.find_lock_files(project)
    if not locks:
        return None
    lock_names = ", ".join(Path(p).name for p in locks)
    return {
        "success": False,
        "message": (
            f"Refusing {command}: KiCad lock file(s) present in {project}: {lock_names}"
        ),
        "lock_files": locks,
        "project_dir": str(project),
    }


# ---------------------------------------------------------------------------
# Snapshot listing / restore / undo
# ---------------------------------------------------------------------------


def _snapshot_dirs(project_dir: Path) -> List[Tuple[float, Path]]:
    """Directories under ``<project>/snapshots`` as (mtime, path), newest first."""
    root = Path(project_dir) / "snapshots"
    if not root.is_dir():
        return []
    entries: List[Tuple[float, Path]] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        entries.append((mtime, child))
    entries.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    return entries


def latest_snapshot(project_dir: Path) -> Optional[Path]:
    """Newest snapshot directory under ``<project>/snapshots``, or ``None``."""
    entries = _snapshot_dirs(Path(project_dir))
    return entries[0][1] if entries else None


def _snapshot_stats(path: Path) -> Tuple[int, int]:
    file_count = 0
    total_bytes = 0
    try:
        for child in path.rglob("*"):
            if child.is_file():
                file_count += 1
                try:
                    total_bytes += child.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return file_count, total_bytes


def list_snapshots(project_dir: Path, limit: int = 20) -> Dict[str, Any]:
    """List project snapshots newest first; never fails for a missing directory."""
    project = Path(project_dir)
    root = project / "snapshots"
    entries = _snapshot_dirs(project)
    total = len(entries)
    snapshots: List[Dict[str, Any]] = []
    for mtime, path in entries[:limit]:
        file_count, total_bytes = _snapshot_stats(path)
        mtime_iso = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        snapshots.append(
            {
                "name": path.name,
                "path": str(path),
                "mtime": mtime_iso,
                "autogenerated": "auto_" in path.name or "auto_before_" in path.name,
                "file_count": file_count,
                "total_bytes": total_bytes,
            }
        )
    result: Dict[str, Any] = {
        "success": True,
        "project_path": str(project),
        "snapshot_dir": str(root),
        "count": len(snapshots),
        "total": total,
        "limit": limit,
        "snapshots": snapshots,
        "coverage": SNAPSHOT_COVERAGE,
    }
    if not root.is_dir():
        result["note"] = (
            f"No snapshots directory at {root}; create one with snapshot_project or a mutation "
            "with autoSnapshot enabled."
        )
    return result


def restore_snapshot_files(
    project_dir: Path, snapshot_dir: Path, pre_restore: bool = True
) -> Dict[str, Any]:
    """Restore a project directory from a snapshot directory.

    Same behaviour as ``restore_snapshot``: copies files from the snapshot
    (skipping any ``snapshots`` path component), and by default first saves a
    pre-restore snapshot under ``<project>/snapshots`` ignoring previous
    snapshots so it cannot nest or recurse. Refuses restoring the project root
    or the snapshots directory itself, and refuses a snapshot that is an
    ancestor of the project.
    """
    project = Path(project_dir).resolve()
    snapshot = Path(snapshot_dir).resolve()
    if not project.is_dir():
        return {"success": False, "message": f"Project directory not found: {project}"}
    if not snapshot.is_dir():
        return {"success": False, "message": f"Snapshot directory not found: {snapshot}"}
    snapshots_root = (project / "snapshots").resolve()
    if snapshot == project or snapshot == snapshots_root:
        return {
            "success": False,
            "message": "snapshotPath must not be the project directory or its snapshots directory",
        }
    if snapshot in project.parents:
        return {
            "success": False,
            "message": "snapshotPath must not contain the project directory",
        }
    pre_restore_path: Optional[str] = None
    if pre_restore:
        base = project / "snapshots"
        base.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        candidate = base / f"{project.name}_pre_restore_{stamp}"
        suffix = 2
        while candidate.exists():
            candidate = base / f"{project.name}_pre_restore_{stamp}_{suffix}"
            suffix += 1
        shutil.copytree(project, candidate, ignore=shutil.ignore_patterns("snapshots"))
        pre_restore_path = str(candidate)
    restored: List[str] = []
    for path in sorted(snapshot.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(snapshot)
        if "snapshots" in relative.parts:
            continue
        dest = project / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        restored.append(str(relative))
    return {
        "success": True,
        "snapshot_path": str(snapshot),
        "project_path": str(project),
        "restored_files": restored,
        "pre_restore_snapshot": pre_restore_path,
        "message": f"Restored {len(restored)} files from {snapshot}",
    }


# ---------------------------------------------------------------------------
# Session controls
# ---------------------------------------------------------------------------


def parse_operating_mode(raw: Optional[str]) -> Dict[str, Any]:
    """Parse KICAD_MCP_OPERATING_MODE like src/tools/operating-mode.ts.

    Empty/unset means ``write``. Aliases ignore case, ``-``, ``_`` and spaces.
    Unknown values fail closed to ``readonly`` and report ``unrecognised``.
    """
    value = (raw or "").strip()
    if value == "":
        return {"raw": raw, "mode": "write", "unrecognised": None}
    key = re.sub(r"[-_\s]", "", value.lower())
    aliases = {"write": "write", "readonly": "readonly", "manufacturing": "manufacturing"}
    mode = aliases.get(key)
    if mode:
        return {"raw": raw, "mode": mode, "unrecognised": None}
    return {"raw": raw, "mode": "readonly", "unrecognised": value}
