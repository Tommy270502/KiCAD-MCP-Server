"""A board edit that reports success is in the board file, whichever way it is made.

Some edits changed only the board in memory: the reply said success, is_dirty said
nothing was unsaved, and DRC and the exports worked on a file without them. Others
edit the file itself: the next auto-save took that for a foreign change and refused,
and so did every one after it.
"""

import os
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

REAL = os.environ.get("KICAD_USE_REAL_PCBNEW") == "1"
stubbed = pytest.mark.skipif(REAL, reason="drives KiCADInterface against the stubbed pcbnew")

IN_MEMORY = {
    "add_gnd_stitching_vias": {},
    "align_components": {},
    "copy_routing_pattern": {},
    "duplicate_component": {},
    "place_component_array": {},
    "route_differential_pair": {},
    "set_board_size": {},
    "set_design_rules": {},
    "suggest_placement": {"apply": True},
}
ON_FILE = [
    "add_fiducials",
    "auto_place_footprint_texts",
    "hierarchical_place",
    "import_svg_logo",
    "mirror_back_side_text",
    "remove_zone",
    "resize_net_traces",
    "ripup_net",
    "route_polyline",
]


def _fake_board(path: Path) -> MagicMock:
    board = MagicMock(name="board")
    board.GetFileName.return_value = str(path)
    return board


@pytest.fixture()
def iface(tmp_path: Path) -> Any:
    with patch("kicad_interface.USE_IPC_BACKEND", False):
        from kicad_interface import KiCADInterface

        iface = KiCADInterface()
    iface.use_ipc = False
    pcb = tmp_path / "p.kicad_pcb"
    pcb.write_text("(kicad_pcb ; as opened)\n")
    iface.board = _fake_board(pcb)
    iface._update_command_handlers()
    iface._record_board_signature()  # as open_project does
    iface._safe_load_board = lambda path: _fake_board(Path(path))
    saved = sys.modules["pcbnew"].SaveBoard
    old, saved.side_effect = (
        saved.side_effect,
        lambda p, b: Path(p).write_text("(kicad_pcb ; saved from memory)\n"),
    )
    with patch("kicad_interface.preserve_project_settings", lambda p: nullcontext()):
        yield iface
    saved.side_effect = old


def _pcb(iface: Any) -> Path:
    return Path(iface.board.GetFileName())


def _answer(iface: Any, command: str, edit: Any = None) -> list:
    """Replace a command by one that runs ``edit`` and reports success; returns its calls."""
    calls: list = []

    def handler(params: dict) -> dict:
        calls.append(params)
        if edit:
            edit()
        return {"success": True}

    iface.command_routes[command] = handler
    return calls


@stubbed
@pytest.mark.unit
@pytest.mark.parametrize("command", IN_MEMORY)
def test_an_edit_in_memory_is_saved(iface, command) -> None:
    _answer(iface, command)
    result = iface.handle_command(command, IN_MEMORY[command])
    assert result["success"], result
    assert "autoSave" not in result
    assert "saved from memory" in _pcb(iface).read_text()


@stubbed
@pytest.mark.unit
@pytest.mark.parametrize(
    "command, params", [("suggest_placement", {}), ("add_gnd_stitching_vias", {"dryRun": True})]
)
def test_a_preview_saves_nothing(iface, command, params) -> None:
    _answer(iface, command)
    assert iface.handle_command(command, params)["success"]
    assert "as opened" in _pcb(iface).read_text()


@stubbed
@pytest.mark.unit
@pytest.mark.parametrize("command", ON_FILE)
def test_the_open_board_follows_an_edit_of_its_file(iface, command) -> None:
    pcb, before = _pcb(iface), iface.board
    _answer(iface, command, lambda: pcb.write_text("(kicad_pcb ; edited by the tool)\n"))
    path = "pcbPath" if command == "import_svg_logo" else "boardPath"
    result = iface.handle_command(command, {path: str(pcb)})
    assert result["success"], result
    assert iface.board is not before and iface.routing_commands.board is iface.board
    assert iface.handle_command("is_dirty", {})["dirty"] is False
    assert iface._auto_save_board()["saved"] is True


@stubbed
@pytest.mark.unit
def test_an_edit_of_another_file_leaves_the_open_board_alone(iface, tmp_path) -> None:
    other = tmp_path / "other.kicad_pcb"
    other.write_text("(kicad_pcb)\n")
    before = iface.board
    _answer(iface, "ripup_net", lambda: other.write_text("(kicad_pcb ; edited)\n"))
    assert iface.handle_command("ripup_net", {"boardPath": str(other), "net": "A"})["success"]
    assert iface.board is before


@stubbed
@pytest.mark.unit
def test_a_file_edit_that_wrote_nothing_reloads_nothing(iface) -> None:
    before = iface.board
    _answer(iface, "ripup_net")
    params = {"boardPath": str(_pcb(iface)), "net": "A", "dryRun": True}
    assert iface.handle_command("ripup_net", params)["success"]
    assert iface.board is before


@stubbed
@pytest.mark.unit
def test_a_file_edit_is_refused_while_memory_holds_unsaved_changes(iface) -> None:
    """Following the file would drop them, and not following it leaves two versions."""
    iface._last_auto_save_status = {"saved": False, "memChangesUnsaved": True}
    calls = _answer(iface, "route_polyline")
    result = iface.handle_command("route_polyline", {"boardPath": str(_pcb(iface))})
    assert result["success"] is False and not calls
    assert "save_project" in result["message"] and "reload_board" in result["message"]


@stubbed
@pytest.mark.unit
def test_the_caller_hears_when_the_changed_file_cannot_be_loaded(iface) -> None:
    pcb = _pcb(iface)
    _answer(iface, "ripup_net", lambda: pcb.write_text("(kicad_pcb ; edited by the tool)\n"))
    iface._safe_load_board = lambda path: None
    result = iface.handle_command("ripup_net", {"boardPath": str(pcb), "net": "A"})
    assert result["success"] is True
    assert "open_project" in result["warnings"][0]


@stubbed
@pytest.mark.unit
def test_a_batch_move_without_saving_counts_as_unsaved(iface) -> None:
    iface.component_commands.batch_move_components = lambda params: {"success": True}
    result = iface.handle_command("batch_move_components", {"moves": {}, "save": False})
    assert result["success"], result
    assert iface.handle_command("is_dirty", {})["dirty"] is True


@pytest.mark.integration
@pytest.mark.real_pcbnew
@pytest.mark.skipif(not REAL, reason="needs KICAD_USE_REAL_PCBNEW=1")
def test_edits_of_both_kinds_can_be_mixed(tmp_path) -> None:
    from kicad_interface import KiCADInterface

    k = KiCADInterface()
    k.use_ipc = False

    def do(command: str, **params: Any) -> dict:
        result = k.handle_command(command, params)
        assert result.get("success"), (command, result)
        assert not result.get("warnings"), (command, result["warnings"])
        return result

    at = lambda x, y: {"x": x, "y": y, "unit": "mm"}  # noqa: E731
    pcb = Path(do("create_project", name="mix", path=str(tmp_path))["project"]["boardPath"])
    for net in ("A", "B", "GND"):
        do("add_net", name=net)
    do("set_board_size", width=60, height=40, unit="mm")
    pair = dict(positiveNet="A", negativeNet="B", layer="B.Cu", width=0.2, gap=0.2)
    do("route_differential_pair", startPos=at(10, 10), endPos=at(30, 10), **pair)
    do("add_via", position=at(10, 20), net="GND", size=0.6, drill=0.3)
    points = [[10, 20], [20, 20], [25, 25]]
    do("route_polyline", boardPath=str(pcb), net="GND", layer="F.Cu", widthMm=0.25, points=points)
    do("add_via", position=at(25, 25), net="GND", size=0.6, drill=0.3)
    svg = tmp_path / "logo.svg"
    svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0H9V9H0Z"/></svg>')
    do("import_svg_logo", pcbPath=str(pcb), svgPath=str(svg), x=40, y=5, width=9, layer="F.Mask")
    do("add_board_text", text="after", position=at(30, 30), layer="F.SilkS", size=1)
    do("set_design_rules", copperEdgeClearance=0.7)

    text = pcb.read_text(encoding="utf-8")
    assert (text.count("(segment"), text.count("(via")) == (4, 2)
    assert text.count('(net "GND")') == 4
    assert text.count("(gr_poly") == 1 and '"after"' in text
    assert '"min_copper_edge_clearance": 0.7' in pcb.with_suffix(".kicad_pro").read_text()
    assert do("is_dirty")["dirty"] is False
