"""MCP handlers for the project netclass manager tools.

Mixed into :class:`KiCADInterface` (see ``python/kicad_interface.py``). All
logic lives in :mod:`commands.netclass`; this module only adapts parameters
and wraps unexpected exceptions in the standard failure shape.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from commands import netclass as nc

logger = logging.getLogger("kicad_interface")


def _fail(message: str, **extra: Any) -> Dict[str, Any]:
    return {"success": False, "message": message, **extra}


class NetclassHandlersMixin:
    def _handle_list_netclasses(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return nc.list_netclasses(params.get("projectPath"))
        except Exception as exc:  # noqa: BLE001
            logger.error("list_netclasses error: %s", exc)
            return _fail(str(exc))

    def _handle_set_netclass(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return nc.set_netclass(
                params.get("projectPath"), params.get("name"), params.get("properties")
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("set_netclass error: %s", exc)
            return _fail(str(exc))

    def _handle_set_netclass_pattern(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return nc.set_netclass_pattern(
                params.get("projectPath"),
                params.get("netClass"),
                params.get("pattern"),
                bool(params.get("remove", False)),
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("set_netclass_pattern error: %s", exc)
            return _fail(str(exc))

    def _handle_audit_netclass_coverage(self, params: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return nc.audit_netclass_coverage(
                params.get("projectPath"), params.get("boardPath")
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("audit_netclass_coverage error: %s", exc)
            return _fail(str(exc))
