import json
import os
import sys
from pathlib import Path

import pytest

PYTHON_DIR = Path(__file__).parent.parent / "python"
sys.path.insert(0, str(PYTHON_DIR))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_pcbnew,
    pytest.mark.linux,
]


@pytest.fixture(autouse=True)
def require_real_pcbnew() -> None:
    if os.environ.get("KICAD_USE_REAL_PCBNEW") != "1":
        pytest.skip("real pcbnew smoke tests require KICAD_USE_REAL_PCBNEW=1")


def test_project_commands_create_and_load_board_with_real_pcbnew(tmp_path: Path) -> None:
    import pcbnew
    from commands.project import ProjectCommands

    version = pcbnew.GetBuildVersion()
    assert version
    assert not str(version).endswith("-stub")

    commands = ProjectCommands()
    result = commands.create_project({"name": "matrix_smoke", "path": str(tmp_path)})

    assert result["success"] is True, result

    board_path = Path(result["project"]["boardPath"])
    assert board_path.exists()

    board = pcbnew.LoadBoard(str(board_path))
    assert board is not None
    assert hasattr(board, "GetFileName")
    assert board.GetFileName().endswith(".kicad_pcb")


def _courtyard_footprint(pcbnew, board, ref, rects_mm, at_mm):
    """Footprint whose F.CrtYd is the given rectangles (mm, relative)."""
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    for x1, y1, x2, y2 in rects_mm:
        shape = pcbnew.PCB_SHAPE(fp, pcbnew.SHAPE_T_RECT)
        shape.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
        shape.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))
        shape.SetLayer(pcbnew.F_CrtYd)
        shape.SetWidth(pcbnew.FromMM(0.05))
        fp.Add(shape)
    board.Add(fp)
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(at_mm[0]), pcbnew.FromMM(at_mm[1])))
    fp.BuildCourtyardCaches()
    return fp


def test_check_courtyard_overlaps_uses_each_courtyard_outline_with_real_pcbnew() -> None:
    """#406: a part between two disjoint courtyard outlines is not an overlap."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    # Two header rows 20 x 2 mm with 8 mm free between them (y 12..20).
    module = _courtyard_footprint(pcbnew, board, "A1", [(0, 0, 20, 2), (0, 10, 20, 12)], (10, 10))
    _courtyard_footprint(pcbnew, board, "R1", [(-1, -0.5, 1, 0.5)], (20, 16))

    assert module.GetCourtyard(pcbnew.F_CrtYd).OutlineCount() == 2

    commands = ComponentCommands(board=board)
    boxes = commands._footprint_courtyard_outline_boxes(module, None)
    assert boxes is not None and len(boxes) == 2
    # One box per header row, with the gap between them left out ...
    upper, lower = sorted(boxes, key=lambda b: b[1])
    assert upper[3] < 13 and lower[1] > 19, boxes
    # ... and together they span exactly the combined courtyard bbox, so
    # per-outline boxes can only drop overlaps the combined box reported.
    union = (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )
    assert union == pytest.approx(commands._footprint_courtyard_bbox(module, None))

    clear = commands.check_courtyard_overlaps({"include_boundary": False})
    assert clear["success"] is True, clear
    assert clear["overlaps"] == []

    # Virtually move R1 onto the second row: now it is an overlap.
    hit = commands.check_courtyard_overlaps(
        {"include_boundary": False, "positions": {"R1": [20.0, 20.5]}}
    )
    assert [{o["a"], o["b"]} for o in hit["overlaps"]] == [{"A1", "R1"}]


def _overlapping(board, **params):
    from commands.component import ComponentCommands

    result = ComponentCommands(board=board).check_courtyard_overlaps(
        {"include_boundary": False, **params}
    )
    assert result["success"] is True, result
    return {frozenset((o["a"], o["b"])): o for o in result["overlaps"]}


def test_courtyards_overlap_only_where_their_shapes_do() -> None:
    """Upright boxes reported 1338 overlaps on KiCad's demo boards that KiCad does not."""
    import pcbnew

    board = pcbnew.BOARD()
    box = [(-2, -1, 2, 1)]
    a = _courtyard_footprint(pcbnew, board, "U1", box, (10, 10))
    b = _courtyard_footprint(pcbnew, board, "U2", box, (11.5, 11.5))
    pair = frozenset(("U1", "U2"))
    # KiCad draws a courtyard in by 5 um on each side, so that touching parts are fine.
    assert _overlapping(board)[pair]["overlap_area_mm2"] == pytest.approx(2.49 * 0.49, abs=1e-3)

    # Side by side at 45 degrees they are 0.12 mm apart, though the boxes around them overlap.
    assert _overlapping(board)[pair]["estimated"] is False
    positions = {"U1": [10, 10, 45], "U2": [11.5, 11.5, 45]}
    assert _overlapping(board, positions=positions) == {}
    assert pair in _overlapping(board, positions=positions, margin=0.1)
    for part in (a, b):
        part.SetOrientationDegrees(45)
        part.BuildCourtyardCaches()
    assert _overlapping(board) == {}


def test_virtual_turn_covers_what_the_real_turn_covers() -> None:
    import pcbnew

    board = pcbnew.BOARD()
    part = _courtyard_footprint(pcbnew, board, "J1", [(0, -0.5, 6, 0.5)], (20, 20))
    _courtyard_footprint(pcbnew, board, "R1", [(-1, -1, 1, 1)], (20, 15))
    planned = {
        angle: set(_overlapping(board, positions={"J1": [20, 20, angle]}))
        for angle in (0, 90, 180, 270)
    }
    for angle, pairs in planned.items():
        part.SetOrientationDegrees(angle)
        part.BuildCourtyardCaches()
        assert set(_overlapping(board)) == pairs, angle
    assert [angle for angle, pairs in planned.items() if pairs] == [90]


def test_parts_on_opposite_sides_do_not_overlap() -> None:
    import pcbnew

    board = pcbnew.BOARD()
    _courtyard_footprint(pcbnew, board, "U1", [(-2, -1, 2, 1)], (10, 10))
    back = _courtyard_footprint(pcbnew, board, "U2", [(-2, -1, 2, 1)], (10, 10))
    assert _overlapping(board)
    back.Flip(back.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    back.BuildCourtyardCaches()
    assert _overlapping(board) == {}


def test_without_a_courtyard_only_the_body_counts() -> None:
    """Neither a name beside the part nor artwork without pads takes up room."""
    import pcbnew

    board = pcbnew.BOARD()

    def part(reference, x, pads=1):
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference(reference)
        fp.Reference().SetTextSize(pcbnew.VECTOR2I(pcbnew.FromMM(3), pcbnew.FromMM(3)))
        for _ in range(pads):
            pad = pcbnew.PAD(fp)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pad.SMDMask())
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
            fp.Add(pad)
        if not pads:
            shape = pcbnew.PCB_SHAPE(fp, pcbnew.SHAPE_T_RECT)
            shape.SetLayer(pcbnew.F_SilkS)
            shape.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(-3), pcbnew.FromMM(-3)))
            shape.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(3), pcbnew.FromMM(3)))
            fp.Add(shape)
        board.Add(fp)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(10)))
        return fp

    part("RESISTOR1", 10)
    part("RESISTOR2", 12)
    part("LOGO", 11, pads=0)
    assert _overlapping(board) == {}
    part("RESISTOR3", 12.9)
    found = _overlapping(board)
    assert set(found) == {frozenset(("RESISTOR2", "RESISTOR3"))}
    assert [o["estimated"] for o in found.values()] == [True]


def _placement_board(pcbnew):
    """40 x 30 mm board with U1, R1 and C1 piled up in one corner."""
    board = pcbnew.BOARD()
    nets = {}
    for name in ("GND", "VCC", "SIG"):
        nets[name] = pcbnew.NETINFO_ITEM(board, name)
        board.Add(nets[name])
    corners = [(0, 0), (40, 0), (40, 30), (0, 30)]
    for a, b in zip(corners, corners[1:] + corners[:1]):
        edge = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_SEGMENT)
        edge.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(a[0]), pcbnew.FromMM(a[1])))
        edge.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(b[0]), pcbnew.FromMM(b[1])))
        edge.SetLayer(pcbnew.Edge_Cuts)
        board.Add(edge)
    parts = {
        "U1": ((-3, -3, 3, 3), [("1", "VCC", -2, -2), ("2", "GND", -2, 2), ("3", "SIG", 2, 0)]),
        "R1": ((-1.5, -0.8, 1.5, 0.8), [("1", "SIG", -0.8, 0), ("2", "GND", 0.8, 0)]),
        # Courtyard centred 1 mm right of the anchor, so its offset turns too.
        "C1": ((-0.5, -0.8, 2.5, 0.8), [("1", "VCC", 0.2, 0), ("2", "GND", 1.8, 0)]),
    }
    for ref, (court, pads) in parts.items():
        fp = _courtyard_footprint(pcbnew, board, ref, [court], (5, 5))
        for number, net, x, y in pads:
            pad = pcbnew.PAD(fp)
            pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
            pad.SetLayerSet(pad.SMDMask())
            pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(0.8), pcbnew.FromMM(0.9)))
            pad.SetNumber(number)
            pad.SetNet(nets[net])
            fp.Add(pad)
            pad.SetFPRelativePosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))
    return board


def test_layout_model_turns_pads_and_courtyards_as_kicad_does() -> None:
    """#607: pad and courtyard positions of a turned part match KiCad's."""
    import pcbnew
    from commands.board_layout import LayoutBoard

    board = _placement_board(pcbnew)
    fp = next(f for f in board.GetFootprints() if f.GetReference() == "C1")
    fp.SetOrientationDegrees(90)  # start from a turned part
    fp.BuildCourtyardCaches()
    part = next(p for p in LayoutBoard(board).parts.values() if p.ref == "C1")
    pad = fp.FindPadByNumber("2")
    for angle in (0, 90, 180, 270, 45):
        fp.SetOrientationDegrees(angle)
        fp.BuildCourtyardCaches()
        anchor, at = fp.GetPosition(), pad.GetPosition()
        real = (pcbnew.ToMM(at.x - anchor.x), pcbnew.ToMM(at.y - anchor.y))
        mine = next((x, y) for p, x, y, _, _ in part.pads_at(angle) if p.number == "2")
        assert mine == pytest.approx(real, abs=2e-3), angle
        box = fp.GetCourtyard(pcbnew.F_CrtYd).BBox()
        x1, y1, x2, y2 = part.court_box(angle)
        kicad = [box.GetLeft() - anchor.x, box.GetTop() - anchor.y]
        kicad += [box.GetRight() - anchor.x, box.GetBottom() - anchor.y]
        assert (x1, y1, x2, y2) == pytest.approx([pcbnew.ToMM(v) for v in kicad], abs=0.06), angle


def test_suggest_placement_is_legal_repeatable_and_previews() -> None:
    import pcbnew
    from commands.board_layout import LayoutBoard
    from commands.component import ComponentCommands

    board = _placement_board(pcbnew)
    commands = ComponentCommands(board=board)
    assert LayoutBoard(board).overlaps()
    first = commands.suggest_placement({})
    assert first["success"] is True, first
    assert all(pcbnew.ToMM(f.GetPosition().x) == 5 for f in board.GetFootprints())
    assert commands.suggest_placement({})["proposals"] == first["proposals"]

    done = commands.suggest_placement({"apply": True, "locked": ["U1"], "bounds": None})
    assert done["success"] is True and "U1" not in done["proposals"], done
    after = LayoutBoard(board)
    assert after.overlaps() == []
    for part in after.parts.values():
        if part.ref != "U1":
            x1, y1, x2, y2 = part.court_box()
            assert part.x + x1 >= 0 and part.y + y1 >= 0
            assert part.x + x2 <= 40 and part.y + y2 <= 30


def _add_segment(board, layer, start_mm, end_mm, width_mm=0.25):
    import pcbnew

    track = pcbnew.PCB_TRACK(board) if pcbnew.IsCopperLayer(layer) else pcbnew.PCB_SHAPE(board)
    track.SetLayer(layer)
    track.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(start_mm[0]), pcbnew.FromMM(start_mm[1])))
    track.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(end_mm[0]), pcbnew.FromMM(end_mm[1])))
    track.SetWidth(pcbnew.FromMM(width_mm))
    board.Add(track)


def test_export_gerber_writes_a_file_for_every_reported_layer(tmp_path: Path) -> None:
    import pcbnew
    from commands.export import ExportCommands

    board = pcbnew.BOARD()
    corners = [(0, 0), (20, 0), (20, 10), (0, 10)]
    for start, end in zip(corners, corners[1:] + corners[:1]):
        _add_segment(board, pcbnew.Edge_Cuts, start, end, width_mm=0.1)
    _add_segment(board, pcbnew.F_Cu, (2, 5), (18, 5))

    board_path = tmp_path / "gerber_smoke.kicad_pcb"
    pcbnew.SaveBoard(str(board_path), board)
    board = pcbnew.LoadBoard(str(board_path))

    out_dir = tmp_path / "gerbers"
    result = ExportCommands(board).export_gerber(
        {"outputDir": str(out_dir), "generateDrillFiles": False}
    )

    assert result["success"] is True, result
    assert "F.Cu" in result["files"]["gerber"]
    assert "Edge.Cuts" in result["files"]["gerber"]

    for layer_name in result["files"]["gerber"]:
        gerber = out_dir / f"gerber_smoke-{layer_name.replace('.', '_')}.gbr"
        assert gerber.is_file(), f"{layer_name} reported but {gerber.name} not written"
        # ClosePlot() flushes the file; an unclosed Gerber has no M02 end marker.
        assert gerber.read_text().rstrip().endswith("M02*"), gerber.name

    # D01 is an interpolation: the track and the four outline edges were drawn.
    assert (out_dir / "gerber_smoke-F_Cu.gbr").read_text().count("D01*") == 1
    assert (out_dir / "gerber_smoke-Edge_Cuts.gbr").read_text().count("D01*") == 4


def _plot_smoke_board(tmp_path: Path):
    import pcbnew

    board = pcbnew.BOARD()
    corners = [(0, 0), (20, 0), (20, 10), (0, 10)]
    for start, end in zip(corners, corners[1:] + corners[:1]):
        _add_segment(board, pcbnew.Edge_Cuts, start, end, width_mm=0.1)
    _add_segment(board, pcbnew.F_Cu, (2, 5), (18, 5))
    board_path = tmp_path / "plot_smoke.kicad_pcb"
    pcbnew.SaveBoard(str(board_path), board)
    return pcbnew.LoadBoard(str(board_path))


def test_export_svg_writes_the_file_it_reports(tmp_path: Path) -> None:
    from commands.export import ExportCommands

    board = _plot_smoke_board(tmp_path)
    result = ExportCommands(board).export_svg(
        {"outputPath": str(tmp_path / "out" / "board.svg"), "layers": ["F.Cu", "Edge.Cuts"]}
    )

    assert result["success"] is True, result
    svg = Path(result["file"]["path"])
    assert svg.name == "plot_smoke-board.svg"
    assert svg.is_file()
    assert "</svg>" in svg.read_text()  # ClosePlot() finished the document


def test_export_pdf_writes_the_file_it_reports(tmp_path: Path) -> None:
    from commands.export import ExportCommands

    board = _plot_smoke_board(tmp_path)
    result = ExportCommands(board).export_pdf({"outputPath": str(tmp_path / "out" / "board.pdf")})

    assert result["success"] is True, result
    pdf = Path(result["file"]["path"])
    assert pdf.name == "plot_smoke-board.pdf"
    assert pdf.read_bytes().startswith(b"%PDF")


def _two_track_project(tmp_path: Path):
    """A project with HV_BUS and LV_SIG tracks 2 mm apart (1.75 mm copper gap)."""
    import shutil

    import pcbnew
    from commands.project import ProjectCommands
    from commands.routing import RoutingCommands

    cli = shutil.which("kicad-cli")
    if not cli:
        pytest.skip("kicad-cli not on PATH")
    if not hasattr(pcbnew.NET_SETTINGS, "SetNetclassPatternAssignment"):
        pytest.skip(
            "KiCad 8: SaveBoard rewrites the .kicad_pro from in-memory NET_SETTINGS, which Python "
            "cannot reach on 8, so the membership the tool writes is dropped by the save; the tool "
            "warns instead (KICAD8_MEMBERSHIP_WARNING)"
        )
    made = ProjectCommands().create_project({"name": "netclass_drc", "path": str(tmp_path)})
    board_path = Path(made["project"]["boardPath"])
    board = pcbnew.LoadBoard(str(board_path))
    routing = RoutingCommands(board)
    for name in ("HV_BUS", "LV_SIG"):
        assert routing.add_net({"name": name})["success"]
    for name, y in (("HV_BUS", 10), ("LV_SIG", 12)):
        track = pcbnew.PCB_TRACK(board)
        track.SetLayer(pcbnew.F_Cu)
        track.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(0), pcbnew.FromMM(y)))
        track.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(y)))
        track.SetWidth(pcbnew.FromMM(0.25))
        track.SetNet(board.FindNet(name))
        board.Add(track)
    return board, board_path, cli


def _drc_clearance_violations(cli: str, board, board_path: Path) -> list:
    import json
    import subprocess

    import pcbnew

    # On KiCad 9 this save also rewrites the .kicad_pro from the in-memory settings.
    pcbnew.SaveBoard(str(board_path), board)
    report = board_path.with_name("drc.json")
    subprocess.run(
        [cli, "pcb", "drc", "--format", "json", "-o", str(report), str(board_path)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return [v for v in json.loads(report.read_text())["violations"] if v["type"] == "clearance"]


def test_create_netclass_assigns_nets_that_kicad_enforces(tmp_path: Path) -> None:
    """create_netclass(nets=...) used to reply with the requested nets while writing none: the
    in-memory call was SetClass, which KiCad 8+ renamed SetNetClass, and membership was never
    written to the project. On KiCad 9 the next SaveBoard also erased the class itself from the
    .kicad_pro. KiCad's own DRC is the judge: two tracks 1.75 mm apart pass at the default
    clearance and fail once one of them is in a 5 mm class."""
    import json

    from commands.routing import RoutingCommands

    board, board_path, cli = _two_track_project(tmp_path)
    result = RoutingCommands(board).create_netclass(
        {"name": "HV", "clearance": 5.0, "nets": ["HV_BUS", "NOT_ON_BOARD"]}
    )
    assert result["success"] is True, result
    assert result["netsAssigned"] == ["HV_BUS"]
    assert result["netsNotAssigned"] == ["NOT_ON_BOARD"]
    assert result["netClass"]["nets"] == ["HV_BUS"]
    assert "NOT_ON_BOARD" in result["warning"]
    pro = json.loads(board_path.with_suffix(".kicad_pro").read_text())
    assert pro["net_settings"]["netclass_assignments"]["HV_BUS"] == ["HV"]

    clearance = _drc_clearance_violations(cli, board, board_path)
    assert clearance, "KiCad did not apply the HV class: no clearance violation at 1.75 mm"
    assert any("5.0000 mm" in v["description"] for v in clearance), clearance


def test_assign_net_to_class_survives_a_board_save(tmp_path: Path) -> None:
    """The same, for a class created first and a net assigned afterwards."""
    from commands.design_rules import DesignRuleCommands
    from commands.routing import RoutingCommands

    board, board_path, cli = _two_track_project(tmp_path)
    assert RoutingCommands(board).create_netclass({"name": "HV", "clearance": 5.0})["success"]
    result = DesignRuleCommands(board).assign_net_to_class({"net": "HV_BUS", "netClass": "HV"})
    assert result["success"] is True and result["persisted"] is True, result

    clearance = _drc_clearance_violations(cli, board, board_path)
    assert any("5.0000 mm" in v["description"] for v in clearance), clearance


def test_assign_net_to_class_moves_a_net_between_classes(tmp_path: Path) -> None:
    """SetNetclassPatternAssignment appends, so HV then LV used to leave the net in the
    composite class HV,LV with HV's 5 mm clearance still winning. After the move, DRC
    must judge the 1.75 mm gap by LV's 0.5 mm."""
    from commands.design_rules import DesignRuleCommands
    from commands.routing import RoutingCommands

    board, board_path, cli = _two_track_project(tmp_path)
    assert RoutingCommands(board).create_netclass({"name": "HV", "clearance": 5.0})["success"]
    assert RoutingCommands(board).create_netclass({"name": "LV", "clearance": 0.5})["success"]
    drc = DesignRuleCommands(board)
    assert drc.assign_net_to_class({"net": "HV_BUS", "netClass": "HV"})["success"]
    assert any(
        "5.0000 mm" in v["description"] for v in _drc_clearance_violations(cli, board, board_path)
    )

    assert drc.assign_net_to_class({"net": "HV_BUS", "netClass": "LV"})["success"]
    clearance = _drc_clearance_violations(cli, board, board_path)
    assert not any("5.0000 mm" in v["description"] for v in clearance), clearance
    settings = board.GetDesignSettings().m_NetSettings
    if hasattr(settings, "GetEffectiveNetClass"):
        assert settings.GetEffectiveNetClass("HV_BUS").GetName() == "LV"


def test_directive_membership_does_not_become_a_pattern(tmp_path: Path) -> None:
    """netclass_assignments come from schematic directives. The in-memory rebuild used to push
    them in as patterns too, and KiCad 9's next SaveBoard writes memory back to
    netclass_patterns, so a directive's membership became a permanent pattern that outlived the
    directive (seen on 9.0.9). Only the tool's own net may come back as a pattern."""
    import json

    import pcbnew
    from commands.design_rules import DesignRuleCommands
    from commands.routing import RoutingCommands

    board, board_path, _cli = _two_track_project(tmp_path)
    assert RoutingCommands(board).create_netclass({"name": "HV", "clearance": 5.0})["success"]
    pcbnew.SaveBoard(str(board_path), board)
    pro = board_path.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text())
    data["net_settings"]["netclass_assignments"] = {"LV_SIG": ["HV"]}  # as a sync writes it
    pro.write_text(json.dumps(data, indent=2))

    board = pcbnew.LoadBoard(str(board_path))
    result = DesignRuleCommands(board).assign_net_to_class({"net": "HV_BUS", "netClass": "HV"})
    assert result["success"] is True, result
    pcbnew.SaveBoard(str(board_path), board)

    patterns = json.loads(pro.read_text())["net_settings"].get("netclass_patterns") or []
    assert {"netclass": "HV", "pattern": "HV_BUS"} in patterns
    assert not [p for p in patterns if p.get("pattern") == "LV_SIG"], patterns


def test_add_via_keeps_its_net_inside_another_nets_zone(tmp_path: Path) -> None:
    """A via placed on its own inside a zone of another net used to be written to the file on
    the zone's net: a non-free via takes its net from the copper it touches when the board is
    saved. add_via now makes a free via, as KiCad's Add Free-Standing Via does."""
    import pcbnew
    from commands.routing import RoutingCommands

    board = pcbnew.BOARD()
    for name in ("PLANE", "SIG"):
        board.Add(pcbnew.NETINFO_ITEM(board, name))
    zone = pcbnew.ZONE(board)
    zone.SetLayer(pcbnew.B_Cu)
    zone.SetNet(board.FindNet("PLANE"))
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in ((0, 0), (20, 0), (20, 20), (0, 20)):
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    board.Add(zone)
    # Save and reload before filling: ZONE_FILLER on a bare in-memory BOARD() segfaults on
    # KiCad 9 (no project attached). A board on disk carries its last fill, so the via lands
    # on filled copper, as it would on a real board.
    seed = tmp_path / "seed.kicad_pcb"
    pcbnew.SaveBoard(str(seed), board)
    board = pcbnew.LoadBoard(str(seed))
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    # KiCad 9 drops nets that nothing uses when it saves; SIG has no items yet.
    if not board.FindNet("SIG"):
        board.Add(pcbnew.NETINFO_ITEM(board, "SIG"))

    result = RoutingCommands(board).add_via(
        {"position": {"x": 10, "y": 10, "unit": "mm"}, "net": "SIG"}
    )
    assert result["success"] is True, result
    assert result["via"]["net"] == "SIG"

    path = tmp_path / "via_in_zone.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    reloaded = pcbnew.LoadBoard(str(path))
    vias = [t for t in reloaded.GetTracks() if t.GetClass() == "PCB_VIA"]
    assert len(vias) == 1
    assert vias[0].GetNetname() == "SIG", "the via was saved on the zone's net"


def test_run_drc_reports_unconnected_pads_with_real_kicad_cli(tmp_path: Path) -> None:
    """Two pads on one net and no copper between them: kicad-cli lists the gap under
    "unconnected_items", which run_drc used to drop."""
    import pcbnew
    from commands.design_rules import DesignRuleCommands

    board = pcbnew.BOARD()
    corners = [(0, 0), (20, 0), (20, 10), (0, 10)]
    for start, end in zip(corners, corners[1:] + corners[:1]):
        _add_segment(board, pcbnew.Edge_Cuts, start, end, width_mm=0.1)
    net = pcbnew.NETINFO_ITEM(board, "SIG")
    board.Add(net)
    for ref, x in (("TP1", 4), ("TP2", 16)):
        fp = pcbnew.FOOTPRINT(board)
        fp.SetReference(ref)
        pad = pcbnew.PAD(fp)
        pad.SetShape(pcbnew.PAD_SHAPE_RECT)
        pad.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        pad.SetLayerSet(pad.SMDMask())
        pad.SetSize(pcbnew.VECTOR2I(pcbnew.FromMM(1), pcbnew.FromMM(1)))
        pad.SetNumber("1")
        fp.Add(pad)
        board.Add(fp)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(5)))
        pad.SetNet(net)
    board_path = tmp_path / "drc_smoke.kicad_pcb"
    pcbnew.SaveBoard(str(board_path), board)

    commands = DesignRuleCommands(pcbnew.LoadBoard(str(board_path)))
    result = commands.run_drc({})

    assert result["success"] is True, result
    assert result["summary"]["by_category"].get("unconnected_items") == 1, result
    saved = json.loads(Path(result["violationsFile"]).read_text())
    gap = [v for v in saved["violations"] if v["category"] == "unconnected_items"][0]
    assert sorted(i["description"].split(" of ")[-1].split(" ")[0] for i in gap["items"]) == [
        "TP1",
        "TP2",
    ]


def test_place_component_puts_pads_on_the_side_it_reports_with_renamed_layers() -> None:
    """With renamed copper layers, a footprint placed on the back has its pads on the back."""
    import pcbnew
    from commands.component import ComponentCommands
    from commands.library import LibraryManager

    library_manager = LibraryManager()
    if not library_manager.find_footprint("Resistor_SMD:R_0805_2012Metric"):
        pytest.skip("KiCad's Resistor_SMD footprint library is not installed")

    board = pcbnew.BOARD()
    board.SetLayerName(pcbnew.F_Cu, "top_layer")
    board.SetLayerName(pcbnew.B_Cu, "bottom_layer")
    commands = ComponentCommands(board=board, library_manager=library_manager)

    def place(ref, layer):
        return commands.place_component(
            {
                "componentId": "Resistor_SMD:R_0805_2012Metric",
                "reference": ref,
                "x": 10,
                "y": 10,
                "layer": layer,
            }
        )

    def pad_copper(ref):
        fp = board.FindFootprintByReference(ref)
        return {lid for pad in fp.Pads() for lid in pad.GetLayerSet().CuStack()}

    for ref, layer, side in (
        ("R1", "F.Cu", pcbnew.F_Cu),
        ("R2", "top_layer", pcbnew.F_Cu),
        ("R3", "B.Cu", pcbnew.B_Cu),
        ("R4", "bottom_layer", pcbnew.B_Cu),
    ):
        assert place(ref, layer)["success"] is True, layer
        assert board.FindFootprintByReference(ref).GetLayer() == side, layer
        assert pad_copper(ref) == {side}, layer

    assert place("R5", "F.SilkS")["success"] is False
    assert board.FindFootprintByReference("R5") is None


def _placed_footprint(pcbnew, board, ref, x_mm):
    fp = pcbnew.FOOTPRINT(board)
    fp.SetReference(ref)
    board.Add(fp)
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x_mm), pcbnew.FromMM(10)))
    return fp


def test_move_component_flips_by_side_on_renamed_copper_layers() -> None:
    """With renamed copper layers, move_component's layer still picks the side."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    board.SetLayerName(pcbnew.F_Cu, "top_layer")
    board.SetLayerName(pcbnew.B_Cu, "bottom_layer")
    fp = _placed_footprint(pcbnew, board, "R1", 10)
    commands = ComponentCommands(board=board)

    def move(layer):
        return commands.move_component({"reference": "R1", "x": 10, "y": 10, "layer": layer})

    assert move("F.Cu")["success"] is True
    assert not fp.IsFlipped()
    assert move("B.Cu")["success"] is True
    assert fp.IsFlipped() and fp.GetLayer() == pcbnew.B_Cu
    assert move("B.Cu")["success"] is True
    assert fp.IsFlipped()
    assert move("top_layer")["success"] is True
    assert not fp.IsFlipped() and fp.GetLayer() == pcbnew.F_Cu
    assert move("bottom_layer")["success"] is True
    assert fp.IsFlipped()
    assert move("F.SilkS")["success"] is False
    assert fp.IsFlipped()


def test_batch_move_components_flips_by_side_on_renamed_copper_layers() -> None:
    """batch_move_components picks the side by layer ID and rolls a flip back on failure."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    board.SetLayerName(pcbnew.F_Cu, "top_layer")
    board.SetLayerName(pcbnew.B_Cu, "bottom_layer")
    fps = {ref: _placed_footprint(pcbnew, board, ref, x) for ref, x in (("R1", 10), ("R2", 20))}
    commands = ComponentCommands(board=board)

    def batch(moves):
        return commands.batch_move_components({"moves": moves, "save": False})

    assert batch({"R1": {"x": 10, "y": 10, "layer": "F.Cu"}})["success"] is True
    assert not fps["R1"].IsFlipped()
    for _ in range(2):
        assert batch({"R1": {"x": 10, "y": 10, "layer": "B.Cu"}})["success"] is True
        assert fps["R1"].IsFlipped() and fps["R1"].GetLayer() == pcbnew.B_Cu
    assert batch({"R1": {"x": 10, "y": 10, "layer": "top_layer"}})["success"] is True
    assert not fps["R1"].IsFlipped()
    assert batch({"R1": {"x": 10, "y": 10, "layer": "bottom_layer"}})["success"] is True
    assert fps["R1"].IsFlipped()

    # An invalid layer anywhere in the batch refuses the whole batch untouched.
    refused = batch(
        {
            "R1": {"x": 50, "y": 50, "layer": "top_layer"},
            "R2": {"x": 60, "y": 60, "layer": "F.SilkS"},
        }
    )
    assert refused["success"] is False and "F.SilkS" in refused["errorDetails"]
    assert fps["R1"].IsFlipped()
    assert fps["R1"].GetPosition() == pcbnew.VECTOR2I(pcbnew.FromMM(10), pcbnew.FromMM(10))

    # A failure after the moves (the board has no file to save to) rolls back
    # the position, the side and the rotation the part had before.
    fps["R2"].SetOrientationDegrees(30)
    failed = commands.batch_move_components(
        {"moves": {"R2": {"x": 70, "y": 70, "rotation": 45, "layer": "bottom_layer"}}}
    )
    assert failed["success"] is False
    assert not fps["R2"].IsFlipped()
    assert fps["R2"].GetPosition() == pcbnew.VECTOR2I(pcbnew.FromMM(20), pcbnew.FromMM(10))
    assert fps["R2"].GetOrientation().AsDegrees() == pytest.approx(30)


def test_group_components_survives_save_and_reload_with_real_pcbnew(tmp_path: Path) -> None:
    """#407: group_components makes a real PCB group that KiCad writes and reads back."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    for ref, x in (("R1", 10), ("R2", 20), ("R3", 30)):
        _placed_footprint(pcbnew, board, ref, x)

    commands = ComponentCommands(board=board)
    result = commands.group_components({"references": ["R1", "R2"], "groupName": "Input filter"})
    assert result["success"] is True, result
    assert result["uuid"]

    # A footprint that is already grouped is refused, naming its group.
    refused = commands.group_components({"references": ["R2", "R3"], "groupName": "Other"})
    assert refused["success"] is False, refused
    assert "R2" in refused["message"] and "Input filter" in refused["message"]

    path = tmp_path / "grouped.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    saved = path.read_text(encoding="utf-8")
    assert saved.count("(group ") == 1 and '"Input filter"' in saved

    reloaded = pcbnew.LoadBoard(str(path))
    parents = {fp.GetReference(): fp.GetParentGroup() for fp in reloaded.GetFootprints()}
    assert parents["R1"] is not None and parents["R1"].GetName() == "Input filter"
    assert parents["R2"] is not None and parents["R2"].GetName() == "Input filter"
    assert parents["R3"] is None


def test_group_components_names_an_unnamed_group_by_uuid_with_real_pcbnew() -> None:
    """An already-grouped footprint whose group has no name is reported by the group's uuid."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    fp = _placed_footprint(pcbnew, board, "R1", 10)
    unnamed = pcbnew.PCB_GROUP(board)
    board.Add(unnamed)
    unnamed.AddItem(fp)

    result = ComponentCommands(board=board).group_components(
        {"references": ["R1"], "groupName": "G"}
    )
    assert result["success"] is False, result
    assert "(in '')" not in result["message"]
    assert unnamed.m_Uuid.AsString() in result["message"]


def test_get_net_pads_lists_only_the_boards_layers_for_a_through_hole_pad() -> None:
    """A PTH pad's layer set holds every copper layer KiCad supports; the
    payload lists only those the board has, not In1.Cu..In30.Cu."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    board.SetCopperLayerCount(4)
    net = pcbnew.NETINFO_ITEM(board, "N1")
    board.Add(net)

    fp = _placed_footprint(pcbnew, board, "J1", 10)
    pad = pcbnew.PAD(fp)
    pad.SetNumber("1")
    pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
    pad.SetLayerSet(pcbnew.PAD.PTHMask())
    pad.SetDrillSize(pcbnew.VECTOR2I(pcbnew.FromMM(1.0), pcbnew.FromMM(1.0)))
    fp.Add(pad)
    pad.SetNet(net)

    result = ComponentCommands(board=board).get_net_pads({"net": "N1"})
    assert result["success"] is True, result
    assert result["padCount"] == 1
    copper = [name for name in result["pads"][0]["layers"] if name.endswith(".Cu")]
    assert sorted(copper) == ["B.Cu", "F.Cu", "In1.Cu", "In2.Cu"], result["pads"][0]["layers"]


def test_check_courtyard_overlaps_ignores_the_courtyard_line_width_with_real_pcbnew() -> None:
    """BBox() grows a courtyard by its 0.05 mm line width, so two courtyards
    0.05 mm apart looked like an overlap. KiCad's DRC does not report them."""
    import pcbnew
    from commands.component import ComponentCommands

    board = pcbnew.BOARD()
    _courtyard_footprint(pcbnew, board, "A1", [(0, 0, 2, 1)], (10, 10))
    # 0.05 mm below A1's courtyard: no overlap.
    _courtyard_footprint(pcbnew, board, "B1", [(0, 0, 2, 1)], (10, 11.05))
    # 0.1 mm into A1's courtyard: an overlap.
    _courtyard_footprint(pcbnew, board, "C1", [(0, 0, 2, 1)], (13, 10))
    _courtyard_footprint(pcbnew, board, "D1", [(0, 0, 2, 1)], (14.9, 10))

    result = ComponentCommands(board=board).check_courtyard_overlaps({"include_boundary": False})
    assert result["success"] is True, result
    pairs = [(o["a"], o["b"]) for o in result["overlaps"]]
    assert pairs == [("C1", "D1")], result["overlaps"]
    assert result["overlaps"][0]["overlap_x_mm"] == pytest.approx(0.1, abs=0.02)


def test_add_mounting_hole_keeps_the_hole_out_of_bom_and_position_files(tmp_path: Path) -> None:
    """Every footprint in KiCad's MountingHole library has
    (attr exclude_from_pos_files exclude_from_bom); a hole the tool makes should too."""
    import pcbnew
    from commands.board.outline import BoardOutlineCommands

    board = pcbnew.BOARD()
    commands = BoardOutlineCommands(board)
    for plated in (False, True):
        result = commands.add_mounting_hole(
            {"position": {"x": 10, "y": 10, "unit": "mm"}, "diameter": 3.2, "plated": plated}
        )
        assert result["success"] is True, result

    path = tmp_path / "holes.kicad_pcb"
    pcbnew.SaveBoard(str(path), board)
    holes = list(pcbnew.LoadBoard(str(path)).GetFootprints())
    assert len(holes) == 2
    for hole in holes:
        assert hole.IsExcludedFromBOM(), hole.GetReference()
        assert hole.IsExcludedFromPosFiles(), hole.GetReference()


def test_tools_refuse_a_layer_the_board_does_not_have() -> None:
    """GetLayerID() resolves In1.Cu on any board; on a two-layer board the tools
    used to add a pour, a track or text there and report success."""
    import pcbnew
    from commands.board.outline import BoardOutlineCommands
    from commands.routing import RoutingCommands

    board = pcbnew.BOARD()
    assert board.GetCopperLayerCount() == 2
    net = pcbnew.NETINFO_ITEM(board, "GND")
    board.Add(net)
    routing = RoutingCommands(board)
    square = [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 10, "y": 10}, {"x": 0, "y": 10}]

    pour = routing.add_copper_pour({"net": "GND", "layer": "In1.Cu", "points": square})
    assert pour["success"] is False and "not enabled" in pour["errorDetails"], pour
    trace = routing.route_trace(
        {"start": {"x": 0, "y": 0}, "end": {"x": 5, "y": 5}, "layer": "In2.Cu", "width": 0.2}
    )
    assert trace["success"] is False and "not enabled" in trace["errorDetails"], trace
    text = BoardOutlineCommands(board).add_text(
        {"text": "X", "position": {"x": 1, "y": 1}, "layer": "In1.Cu", "size": 1}
    )
    assert text["success"] is False and "not enabled" in text["errorDetails"], text
    assert len(board.Zones()) == 0 and len(board.GetTracks()) == 0

    # The board's own layers still work.
    pour = routing.add_copper_pour({"net": "GND", "layer": "B.Cu", "points": square})
    assert pour["success"] is True, pour


def test_set_design_rules_defaults_survive_save_and_reload(tmp_path: Path) -> None:
    """The custom track/via size set_design_rules used to rely on is editor state
    that KiCad does not save; the Default net class carries the values over."""
    import pcbnew
    from commands.design_rules import DesignRuleCommands
    from commands.project import ProjectCommands

    if not hasattr(pcbnew.NET_SETTINGS, "GetDefaultNetclass"):
        pytest.skip("KiCad 8: NET_SETTINGS has no GetDefaultNetclass() in Python")
    made = ProjectCommands().create_project({"name": "rules_persist", "path": str(tmp_path)})
    board_path = Path(made["project"]["boardPath"])
    board = pcbnew.LoadBoard(str(board_path))

    result = DesignRuleCommands(board).set_design_rules(
        {"trackWidth": 0.3, "viaDiameter": 0.9, "viaDrill": 0.45}
    )
    assert result["success"] is True, result
    pcbnew.SaveBoard(str(board_path), board)

    reloaded = pcbnew.LoadBoard(str(board_path))
    default = reloaded.GetDesignSettings().m_NetSettings.GetDefaultNetclass()
    assert pcbnew.ToMM(default.GetTrackWidth()) == pytest.approx(0.3)
    assert pcbnew.ToMM(default.GetViaDiameter()) == pytest.approx(0.9)
    assert pcbnew.ToMM(default.GetViaDrill()) == pytest.approx(0.45)


TEMPLATE_RULES = {"min_clearance": 0.3, "min_track_width": 0.15}


def _template_board(tmp_path: Path) -> Path:
    """A 4-layer template board whose .kicad_pro has its own rules and a pwr net class.

    The project file starts from the full structure the server writes (with the
    net_settings version KiCad 9 needs to read the classes) rather than a stub.
    """
    import pcbnew
    from utils.kicad_project import write_kicad_pro

    template_dir = tmp_path / "tpl"
    template_dir.mkdir()
    template_pcb = template_dir / "tpl.kicad_pcb"
    template = pcbnew.BOARD()
    template.SetCopperLayerCount(4)
    template.SetLayerName(pcbnew.F_Cu, "top_copper")
    pcbnew.SaveBoard(str(template_pcb), template)
    template_pro = template_dir / "tpl.kicad_pro"
    write_kicad_pro(str(template_pro))
    project = json.loads(template_pro.read_text(encoding="utf-8"))
    project.setdefault("board", {}).setdefault("design_settings", {}).setdefault(
        "rules", {}
    ).update(TEMPLATE_RULES)
    classes = project["net_settings"]["classes"]
    classes[0]["clearance"] = 0.3
    classes.append({**classes[0], "name": "pwr", "clearance": 0.5, "priority": 0})
    template_pro.write_text(json.dumps(project, indent=2), encoding="utf-8")
    return template_pcb


def test_create_project_copies_a_template_board(tmp_path: Path) -> None:
    """create_project's template: layers from the board, rules from the .kicad_pro.

    It failed with "'BOARD' object has no attribute 'SetLayerStack'", and the
    design rules it copied would have been lost on save: KiCad keeps them in
    the project file.
    """
    import pcbnew
    from commands.project import ProjectCommands

    template_pcb = _template_board(tmp_path)
    rules = TEMPLATE_RULES

    result = ProjectCommands().create_project(
        {"name": "from_tpl", "path": str(tmp_path / "new"), "template": str(template_pcb)}
    )

    assert result["success"] is True, result
    board = pcbnew.LoadBoard(result["project"]["boardPath"])
    assert board.GetCopperLayerCount() == 4
    assert board.GetLayerName(pcbnew.F_Cu) == "top_copper"
    project = json.loads(Path(result["project"]["path"]).read_text(encoding="utf-8"))
    copied_rules = project["board"]["design_settings"]["rules"]
    assert {key: copied_rules[key] for key in rules} == rules
    assert [c["name"] for c in project["net_settings"]["classes"]] == ["Default", "pwr"]
    # The rest of the generated project file is kept.
    assert project["sheets"] and "meta" in project


def test_route_pad_to_pad_adds_a_via_between_sides_with_renamed_layers() -> None:
    """With renamed copper layers, a front pad and a back pad are still joined through a via."""
    import pcbnew
    from commands.library import LibraryManager
    from commands.routing import RoutingCommands

    found = LibraryManager().find_footprint("Resistor_SMD:R_0805_2012Metric")
    if not found:
        pytest.skip("KiCad's Resistor_SMD footprint library is not installed")

    board = pcbnew.BOARD()
    board.SetLayerName(pcbnew.F_Cu, "top_layer")
    board.SetLayerName(pcbnew.B_Cu, "bottom_layer")
    for ref, x_mm, back in (("R1", 10, False), ("R2", 20, True)):
        fp = pcbnew.FootprintLoad(*found)
        fp.SetReference(ref)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x_mm), pcbnew.FromMM(10)))
        board.Add(fp)
        if back:
            fp.Flip(fp.GetPosition(), False)

    result = RoutingCommands(board=board).route_pad_to_pad(
        {"fromRef": "R1", "fromPad": "2", "toRef": "R2", "toPad": "1"}
    )

    assert result["success"] is True, result
    assert result.get("via_added") is True, result
    tracks = list(board.GetTracks())
    vias = [t for t in tracks if t.GetClass() == "PCB_VIA"]
    segments = [t for t in tracks if t.GetClass() == "PCB_TRACK"]
    assert len(vias) == 1
    assert sorted(t.GetLayer() for t in segments) == sorted([pcbnew.F_Cu, pcbnew.B_Cu])


def test_placement_clearance_sees_silkscreen_with_real_pcbnew() -> None:
    """silk_bbox comes from the F.Silkscreen drawings, so overlapping silk is reported."""
    import pcbnew
    from commands.component import ComponentCommands
    from commands.library import LibraryManager

    found = LibraryManager().find_footprint("Resistor_SMD:R_0805_2012Metric")
    if not found:
        pytest.skip("KiCad's Resistor_SMD footprint library is not installed")

    board = pcbnew.BOARD()
    for ref, x_mm in (("R1", 10.0), ("R2", 10.2)):
        fp = pcbnew.FootprintLoad(*found)
        fp.SetReference(ref)
        fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x_mm), pcbnew.FromMM(10)))
        board.Add(fp)
    commands = ComponentCommands(board=board)

    geometry = commands.get_component_geometry({"reference": "R1"})["geometry"]
    assert geometry["silk_bbox"] is not None
    assert geometry["fab_bbox"] is not None

    result = commands.check_placement_clearance({"refs": ["R1", "R2"]})
    assert result["success"] is True, result
    assert result["summary"].get("silk_overlap", 0) >= 1, result["summary"]


def test_create_project_template_rules_survive_reloading_in_the_same_process(
    tmp_path: Path,
) -> None:
    """#655: after create_project with a template, a later load in the same process
    still has the template's rules and net classes.

    pcbnew keeps one project per path for the whole process and LoadBoard reuses
    it. create_project used to save the board before writing the .kicad_pro, so
    that project held KiCad's defaults: open_project then read a minimum
    clearance of 0 although the file said 0.3.
    """
    import pcbnew
    from commands.project import ProjectCommands

    template_pcb = _template_board(tmp_path)
    commands = ProjectCommands()
    result = commands.create_project(
        {"name": "reopened", "path": str(tmp_path / "new"), "template": str(template_pcb)}
    )
    assert result["success"] is True, result

    opened = commands.open_project({"filename": result["project"]["path"]})
    assert opened["success"] is True, opened
    for board in (commands.board, pcbnew.LoadBoard(result["project"]["boardPath"])):
        settings = board.GetDesignSettings()
        assert pcbnew.ToMM(settings.m_MinClearance) == pytest.approx(0.3)
        assert pcbnew.ToMM(settings.m_TrackMinWidth) == pytest.approx(0.15)
        net_settings = settings.m_NetSettings
        if hasattr(net_settings, "GetNetclasses"):  # KiCad 9+
            assert "pwr" in [str(name) for name in net_settings.GetNetclasses().keys()]
