"""Run kicad-cli's DRC on a board and say in few words what it found.

Used by autoroute to check its own work. ``run_drc`` stays the full report; this is the short count, plus the
open connections by name (``U1.13 to J1.A7 USB_D-``).
"""

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from utils.kicad_cli import resolve_kicad_cli
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

_PAD_RE = re.compile(r"[Pp]ad (\S+) \[([^\]]*)\] of (\S+)")
_NET_RE = re.compile(r"\[([^\]]*)\]")


def short_net(name: str) -> str:
    """``/Power/USB_D-`` as ``USB_D-``: the part a reader knows the net by."""
    return name.rsplit("/", 1)[-1] if name.startswith("/") else name


def _item_name(item: Dict[str, Any]) -> str:
    text = item.get("description", "")
    pad = _PAD_RE.search(text)
    if pad:
        return f"{pad.group(3)}.{pad.group(1)}"
    pos = item.get("pos") or {}
    kind = "via" if text.startswith("Via") else "pour" if text.startswith("Zone") else "track"
    return f"{kind} at ({pos.get('x', 0):.1f}, {pos.get('y', 0):.1f})"


def _connection_net(items: List[Dict[str, Any]]) -> str:
    found = (_NET_RE.search(i.get("description", "")) for i in items)
    return next((m.group(1) for m in found if m), "")


def connection_text(items: List[Dict[str, Any]]) -> str:
    """One open connection: ``U1.13 to J1.A7 USB_D-``."""
    names = [_item_name(i) for i in items[:2]]
    net = _connection_net(items)
    return " to ".join(names) + (f" {short_net(net)}" if net else "")


def drc_report(
    board_path: str, board: Optional[Any] = None, timeout_s: float = 240.0
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(kicad-cli's JSON report, None) or (None, why the check did not run).

    With *board*, the board in memory is checked: it is written to a temporary folder
    together with the project and rule files of *board_path*. The zones are refilled for
    the check only; no file of the project changes.
    """
    from commands.design_rules import DesignRuleCommands

    cli = resolve_kicad_cli()
    if not cli:
        return None, "kicad-cli was not found"
    stem = os.path.splitext(os.path.basename(board_path))[0]
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-drc-") as tmp:
        copy = os.path.join(tmp, stem + ".kicad_pcb")
        try:
            for ext in (".kicad_pro", ".kicad_dru"):
                side = os.path.splitext(board_path)[0] + ext
                if os.path.exists(side):
                    shutil.copy(side, os.path.join(tmp, stem + ext))
            if board is None:
                shutil.copy(board_path, copy)
            else:
                from commands.routing import _write_board_copy

                _write_board_copy(board, copy)
        except Exception as exc:
            return None, f"could not write a board copy ({exc})"
        report = os.path.join(tmp, "drc.json")
        refill = ["--refill-zones"] if DesignRuleCommands._cli_supports_refill(cli) else []
        cmd = [cli, "pcb", "drc", "--all-track-errors", *refill]
        cmd += ["--format", "json", "--units", "mm", "-o", report, copy]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
                stdin=subprocess.DEVNULL,
                creationflags=windows_no_console_flags(),
            )
            with open(report, encoding="utf-8") as fh:
                return json.load(fh), None
        except subprocess.TimeoutExpired:
            return None, f"DRC took longer than {timeout_s:.0f} s"
        except (OSError, ValueError) as exc:
            tail = " ".join(str(getattr(locals().get("proc"), "stderr", "") or "").split())[-200:]
            return None, f"kicad-cli wrote no DRC report ({tail or exc})"


def summarize(report: Dict[str, Any]) -> Dict[str, Any]:
    """Counts per severity and type, and the open connections by name."""
    types: Dict[str, Dict[str, int]] = {"error": {}, "warning": {}}
    for v in report.get("violations", []):
        side = types.setdefault(v.get("severity", "error"), {})
        side[v.get("type", "?")] = side.get(v.get("type", "?"), 0) + 1
    open_items = report.get("unconnected_items") or []
    return {
        "errors": sum(types["error"].values()),
        "warnings": sum(types["warning"].values()),
        "errorTypes": types["error"],
        "warningTypes": types["warning"],
        "unconnected": [connection_text(u.get("items", [])) for u in open_items],
        "openNets": sorted({_connection_net(u.get("items", [])) for u in open_items}),
    }


def drc_summary(board_path: str, board: Optional[Any] = None) -> Dict[str, Any]:
    """`summarize` of a fresh DRC run, or ``{"notVerified": reason}``."""
    report, why = drc_report(board_path, board)
    return summarize(report) if report is not None else {"notVerified": why}


def counts_text(types: Dict[str, int]) -> str:
    return ", ".join(f"{n} {t}" for t, n in sorted(types.items(), key=lambda kv: -kv[1]))


def drc_line(summary: Dict[str, Any]) -> str:
    """``DRC: 2 errors (2 clearance), 5 warnings (5 silk_overlap), 0 unconnected``."""
    if summary.get("notVerified"):
        return f"DRC: not verified: {summary['notVerified']}"
    parts = []
    for word in ("error", "warning"):
        kinds = counts_text(summary[f"{word}Types"])
        parts.append(f"{summary[word + 's']} {word}s" + (f" ({kinds})" if kinds else ""))
    return f"DRC: {', '.join(parts)}, {len(summary['unconnected'])} unconnected"
