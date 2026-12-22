"""A symbol or footprint made a moment ago is found.

The library tables and the footprint names are read once per project. A library
registered later, or a footprint added to a known one, stayed "not found" until
the server was restarted or another project was opened.
"""

import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(
        os.environ.get("KICAD_USE_REAL_PCBNEW") == "1",
        reason="drives KiCADInterface against the stubbed pcbnew",
    ),
]

PINS = [{"name": "A", "number": "1", "type": "passive", "at": {"x": -5.08, "y": 0, "angle": 0}}]
PAD = {"number": "1", "type": "smd", "shape": "rect", "at": {"x": 0, "y": 0}}
PADS = [{**PAD, "size": {"w": 1, "h": 1}}]


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs a command as the MCP server does, in a project whose libraries are loaded."""
    monkeypatch.setenv("KICAD_SKIP_SYMBOL_WARMUP", "1")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "config").mkdir()
    (tmp_path / "p.kicad_pro").write_text("{}", encoding="utf-8")
    (tmp_path / "Old.kicad_sym").write_text("(kicad_symbol_lib (version 20241209))\n")
    row = '(lib (name "Old")(type "KiCad")(uri "${KIPRJMOD}/Old.kicad_sym")(options "")(descr ""))'
    (tmp_path / "sym-lib-table").write_text(f"(sym_lib_table\n  (version 7)\n  {row}\n)\n")
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        iface = KiCADInterface()
    iface.use_ipc = False
    iface._refresh_project_context_for_board(str(tmp_path / "p.kicad_pcb"))

    def run(command: str, ok: bool = True, **params: Any) -> Any:
        result = iface.handle_command(command, params)
        assert result.get("success") is ok, (command, result)
        return result

    run.iface = iface  # type: ignore[attr-defined]
    return run


def test_a_symbol_library_is_found_after_registering(server: Any, tmp_path: Path) -> None:
    lib = str(tmp_path / "My.kicad_sym")
    server("create_symbol", libraryPath=lib, name="NEW1", pins=PINS)
    server("search_symbols", query="NEW1", projectPath=str(tmp_path))
    server("get_symbol_info", ok=False, symbol="My:NEW1", projectPath=str(tmp_path))
    server("register_symbol_library", libraryPath=lib, libraryName="My", projectPath=str(tmp_path))
    server("get_symbol_info", symbol="My:NEW1", projectPath=str(tmp_path))
    server("get_symbol_info", symbol="My:NEW1")


def test_a_second_symbol_in_a_known_library_is_found(server: Any, tmp_path: Path) -> None:
    lib = str(tmp_path / "My.kicad_sym")
    server("create_symbol", libraryPath=lib, name="NEW1", pins=PINS)
    server("register_symbol_library", libraryPath=lib, libraryName="My", projectPath=str(tmp_path))
    server("get_symbol_info", symbol="My:NEW1")
    server("create_symbol", libraryPath=lib, name="NEW2", pins=PINS)
    server("get_symbol_info", symbol="My:NEW2")


def test_footprints_are_found_by_every_command(server: Any, tmp_path: Path) -> None:
    lib = str(tmp_path / "My.pretty")
    server("create_footprint", libraryPath=lib, name="F1", pads=PADS)
    server(
        "register_footprint_library", libraryPath=lib, libraryName="My", projectPath=str(tmp_path)
    )
    assert server("list_library_footprints", library="My")["footprints"] == ["F1"]
    server("create_footprint", libraryPath=lib, name="F2", pads=PADS)
    assert sorted(server("list_library_footprints", library="My")["footprints"]) == ["F1", "F2"]
    assert server.iface.component_commands.library_manager.find_footprint("My:F2")
    assert server.iface.footprint_library.find_footprint("My:F2")
