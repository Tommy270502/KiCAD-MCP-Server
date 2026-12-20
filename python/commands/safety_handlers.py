"""MCP handlers for the safety toolbox: project policy, snapshots & session controls.

Mixed into :class:`KiCADInterface` alongside the quality mixin. Pure logic lives
in :mod:`commands.safety`; these handlers only wire parameters, return shapes and
read the environment. Mutating sidecar/restore handlers are deliberately not in
the TypeScript READ_ONLY_TOOLS set.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from commands import quality as q
from commands import safety

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


SESSION_COVERAGE = (
    "Effective environment values as reported by this Python process only. "
    "KICAD_MCP_OPERATING_MODE is parsed like src/tools/operating-mode.ts (unknown values fail "
    "closed to readonly); KICAD_MCP_TOOLBOXES is reported raw. Operating-mode and toolbox "
    "visibility is enforced in the TypeScript server layer, not here; Python handle_command "
    "enforces the project policy's autoSnapshot and blockWritesWhileLocked flags. This report "
    "does not prove which tools a client can see."
)


class SafetyHandlersMixin:
    # -- policy sidecar -----------------------------------------------------
    def _handle_get_safety_policy(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            project = Path(params["projectPath"])
            loaded = safety.load_policy(project)
            return {
                "success": True,
                **loaded,
                "coverage": safety.POLICY_COVERAGE,
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"get_safety_policy error: {exc}")
            return _fail(str(exc))

    def _handle_set_safety_policy(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            project = Path(params["projectPath"])
            if not project.is_dir():
                return _fail(f"Project directory not found: {project}")
            if "update" not in params or params.get("update") is None:
                return _fail("update must be a JSON object")
            update = params["update"]
            error = safety.validate_policy_update(update)
            if error:
                return _fail(error)
            current = safety.load_policy(project)
            merged: Dict[str, bool] = {
                key: bool(current[key]) for key in safety.POLICY_DEFAULTS
            }
            merged.update(update)
            target = safety.save_policy(project, merged)
            return {
                "success": True,
                "policy": merged,
                "path": str(target),
                "coverage": safety.POLICY_COVERAGE,
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"set_safety_policy error: {exc}")
            return _fail(str(exc))

    # -- snapshots ----------------------------------------------------------
    def _handle_list_snapshots(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            project = Path(params["projectPath"])
            limit = params.get("limit", 20)
            if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
                return _fail("limit must be a positive integer")
            return safety.list_snapshots(project, limit)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"list_snapshots error: {exc}")
            return _fail(str(exc))

    def _handle_undo_last_mutation(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Restore the newest (or named) snapshot of a project directory.

        Uses the same file-restore logic as restore_snapshot, including the
        pre-restore checkpoint by default, and refuses restoring the project
        root or the snapshots directory itself.
        """
        try:
            project = Path(params["projectPath"]).resolve()
            if not project.is_dir():
                return _fail(f"Project directory not found: {project}")
            snapshots_root = (project / "snapshots").resolve()
            explicit = params.get("snapshotPath")
            if explicit:
                snapshot = Path(explicit).resolve()
                if not snapshot.is_dir():
                    return _fail(f"Snapshot directory not found: {snapshot}")
                if snapshot == project or snapshot == snapshots_root:
                    return _fail(
                        "snapshotPath must not be the project directory or its snapshots directory"
                    )
            else:
                snapshot = safety.latest_snapshot(project)
                if snapshot is None:
                    return _fail(f"No snapshots found under {snapshots_root}")
            pre_restore = bool(params.get("preRestoreSnapshot", True))
            result = safety.restore_snapshot_files(project, snapshot, pre_restore=pre_restore)
            if result.get("success"):
                result.setdefault("snapshot_name", Path(result["snapshot_path"]).name)
            return result
        except Exception as exc:  # noqa: BLE001
            logger.error(f"undo_last_mutation error: {exc}")
            return _fail(str(exc))

    # -- session controls ---------------------------------------------------
    def _handle_get_session_controls(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            raw_mode = os.environ.get("KICAD_MCP_OPERATING_MODE")
            mode = safety.parse_operating_mode(raw_mode)
            raw_toolboxes = os.environ.get("KICAD_MCP_TOOLBOXES")
            raw_auto = os.environ.get("KICAD_MCP_AUTO_SNAPSHOT")
            env_auto = raw_auto == "1"
            dev_present = "KICAD_MCP_DEV" in os.environ

            project_report: Optional[Dict[str, Any]] = None
            project_arg = params.get("projectPath")
            if project_arg:
                project = Path(project_arg)
                if not project.is_dir():
                    project_report = {
                        "path": str(project),
                        "exists": False,
                        "error": f"Project directory not found: {project}",
                    }
                else:
                    policy = safety.load_policy(project)
                    locks = q.find_lock_files(project)
                    snapshots = safety.list_snapshots(project, limit=1)
                    latest = snapshots["snapshots"][0]["name"] if snapshots["snapshots"] else None
                    policy_auto = bool(policy.get("autoSnapshot"))
                    effective_auto = env_auto or policy_auto
                    if env_auto and policy_auto:
                        source = "both"
                    elif env_auto:
                        source = "env"
                    elif policy_auto:
                        source = "policy"
                    else:
                        source = "none"
                    project_report = {
                        "path": str(project),
                        "exists": True,
                        "policy": {key: policy[key] for key in safety.POLICY_DEFAULTS},
                        "policy_source": policy.get("source"),
                        "policy_error": policy.get("policy_error"),
                        "lock_files": locks,
                        "locked": bool(locks),
                        "snapshot_count": snapshots["total"],
                        "latest_snapshot": latest,
                        "policy_auto_snapshot": policy_auto,
                        "auto_snapshot_enabled": effective_auto,
                        "auto_snapshot_source": source,
                    }
            return {
                "success": True,
                "operating_mode": mode,
                "toolboxes": raw_toolboxes,
                "auto_snapshot": {"raw": raw_auto, "enabled": env_auto},
                "dev_mode_present": dev_present,
                "project": project_report,
                "coverage": SESSION_COVERAGE,
            }
        except Exception as exc:  # noqa: BLE001
            logger.error(f"get_session_controls error: {exc}")
            return _fail(str(exc))
