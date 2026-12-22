"""set_design_rules sets the copper-to-edge limit (board and per net) and the sharpest trace bend.

A plated or exposed copper edge has to come closer to the outline than the rest
of the copper may, and KiCad accepts 90 degree trace corners unless a rule
forbids them; until now both took a hand-written .kicad_dru file.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.design_rules import DesignRuleCommands  # noqa: E402

pytestmark = pytest.mark.unit

BY_HAND = '(version 1)\n\n# mine\n(rule "By hand"\n  (constraint hole_size (min 0.3mm))\n)\n'


def board_with(tmp_path, *nets):
    board = MagicMock(name="board")
    board.GetFileName.return_value = str(tmp_path / "b.kicad_pcb")
    board.GetNetInfo.return_value.NetsByName.return_value.has_key.side_effect = nets.__contains__
    return board


def rules(tmp_path):
    return (tmp_path / "b.kicad_dru").read_text(encoding="utf-8")


def test_the_board_limit_is_set(tmp_path):
    board = board_with(tmp_path)
    result = DesignRuleCommands(board).set_design_rules({"copperEdgeClearance": 0.3})
    assert result["success"] is True, result
    assert board.GetDesignSettings.return_value.m_CopperEdgeClearance == 300000
    assert result["rules"]["copperEdgeClearance"] == 0.3
    assert not (tmp_path / "b.kicad_dru").exists()


def test_a_net_gets_its_own_limit_next_to_rules_made_by_hand(tmp_path):
    (tmp_path / "b.kicad_dru").write_text(BY_HAND, encoding="utf-8")
    commands = DesignRuleCommands(board_with(tmp_path, "EDGE", "GND"))
    result = commands.set_design_rules({"edgeClearanceByNet": {"EDGE": 0.2, "GND": 0}})
    assert result["success"] is True, result
    assert rules(tmp_path) == BY_HAND + (
        '\n(rule "mcp_edge_clearance_EDGE"\n'
        "  (condition \"A.NetName == 'EDGE'\")\n"
        "  (constraint edge_clearance (min 0.2mm))\n)\n"
        '\n(rule "mcp_edge_clearance_GND"\n'
        "  (condition \"A.NetName == 'GND'\")\n"
        "  (constraint edge_clearance (min 0mm))\n)\n"
    )
    assert result["ruleFile"] == str(tmp_path / "b.kicad_dru")


def test_setting_a_net_again_replaces_its_rule(tmp_path):
    commands = DesignRuleCommands(board_with(tmp_path, "EDGE"))
    commands.set_design_rules({"edgeClearanceByNet": {"EDGE": 0.2}})
    commands.set_design_rules({"edgeClearanceByNet": {"EDGE": 0.25}})
    assert rules(tmp_path).count("(rule ") == 1 and "(min 0.25mm)" in rules(tmp_path)


@pytest.mark.parametrize(
    "by_net, word",
    [
        ({"EDGE": 0.2, "EGDE": 0.2}, "EGDE"),
        ({"EDGE": -0.1}, "EDGE"),
        ({"EDGE": "0.2"}, "EDGE"),
        ({"A'B": 0.2}, "A'B"),
        ([0.2], "edgeClearanceByNet"),
    ],
)
def test_a_wrong_net_or_value_changes_nothing(tmp_path, by_net, word):
    board = board_with(tmp_path, "EDGE", "A'B")
    settings = board.GetDesignSettings.return_value
    settings.m_CopperEdgeClearance = 500000
    result = DesignRuleCommands(board).set_design_rules(
        {"copperEdgeClearance": 0.3, "edgeClearanceByNet": by_net}
    )
    assert result["success"] is False and word in result["errorDetails"]
    assert settings.m_CopperEdgeClearance == 500000
    assert not (tmp_path / "b.kicad_dru").exists()


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="needs kicad-cli")
def test_kicad_follows_the_rule_for_that_net_only(tmp_path):
    """Two tracks 0.3 mm from the outline, 0.5 mm required: only EDGE may stay."""

    def track(net, y):
        return (
            f'(segment (start 0.4 {y}) (end 0.4 {y + 2}) (width 0.2) (layer "F.Cu") (net "{net}"))'
        )

    edge = '(stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts")'
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20260206) (generator "t") (general (thickness 1.6)) (paper "A4")\n'
        '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
        f"(gr_rect (start 0 0) (end 10 10) {edge})\n"
        f'{track("EDGE", 2)}\n{track("SIG", 6)}\n)\n',
        encoding="utf-8",
    )
    rule = {"min_copper_edge_clearance": 0.5}
    (tmp_path / "b.kicad_pro").write_text(
        json.dumps({"board": {"design_settings": {"rules": rule}}, "meta": {"version": 3}}),
        encoding="utf-8",
    )

    def too_close():
        out = tmp_path / "drc.json"
        command = ["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(out)]
        subprocess.run([*command, str(tmp_path / "b.kicad_pcb")], check=True, capture_output=True)
        found = json.loads(out.read_text(encoding="utf-8"))["violations"]
        hits = [v for v in found if v["type"] == "copper_edge_clearance"]
        return sorted(net for net in ("EDGE", "SIG") for v in hits if f"[{net}]" in str(v))

    assert too_close() == ["EDGE", "SIG"]
    commands = DesignRuleCommands(board_with(tmp_path, "EDGE", "SIG"))
    commands.set_design_rules({"edgeClearanceByNet": {"EDGE": 0.2}})
    assert too_close() == ["SIG"]


BENDS = '(rule "mcp_trace_bend"\n  (constraint track_angle (min 134))\n)\n'


def test_a_limit_for_trace_bends_is_written_next_to_rules_made_by_hand(tmp_path):
    (tmp_path / "b.kicad_dru").write_text(BY_HAND, encoding="utf-8")
    commands = DesignRuleCommands(board_with(tmp_path))
    result = commands.set_design_rules({"maxTraceBend": 45})
    assert result["success"] is True, result
    assert rules(tmp_path) == BY_HAND + "\n" + BENDS
    assert result["ruleFile"] == str(tmp_path / "b.kicad_dru")
    commands.set_design_rules({"maxTraceBend": 45})
    assert rules(tmp_path).count("mcp_trace_bend") == 1


@pytest.mark.parametrize("bend, angle", [(45, 134), (22.5, 157), (90, 89), (44.9, 134)])
def test_the_bend_limit_is_a_whole_angle_just_below_the_corner(tmp_path, bend, angle):
    """KiCad rounds the number in the rule: 134.5 would become 135 and hit good 45 degree steps."""
    DesignRuleCommands(board_with(tmp_path)).set_design_rules({"maxTraceBend": bend})
    assert f"(constraint track_angle (min {angle}))" in rules(tmp_path)


@pytest.mark.parametrize("bend", [0, -45, 180, "45", True])
def test_a_wrong_bend_limit_changes_nothing(tmp_path, bend):
    board = board_with(tmp_path)
    settings = board.GetDesignSettings.return_value
    settings.m_CopperEdgeClearance = 500000
    result = DesignRuleCommands(board).set_design_rules(
        {"copperEdgeClearance": 0.3, "maxTraceBend": bend}
    )
    assert result["success"] is False and "maxTraceBend" in result["errorDetails"]
    assert settings.m_CopperEdgeClearance == 500000
    assert not (tmp_path / "b.kicad_dru").exists()


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="needs kicad-cli")
def test_kicad_reports_a_90_degree_corner_and_accepts_45_degree_steps(tmp_path):
    def track(net, *points):
        return "\n".join(
            f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.2) (layer "F.Cu") (net "{net}"))'
            for a, b in zip(points, points[1:])
        )

    edge = '(stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts")'
    (tmp_path / "b.kicad_pcb").write_text(
        '(kicad_pcb (version 20260206) (generator "t") (general (thickness 1.6)) (paper "A4")\n'
        '(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))\n'
        f"(gr_rect (start 0 0) (end 40 20) {edge})\n"
        f'{track("SQUARE", (5, 5), (10, 5), (10, 10))}\n'
        # corners off by the last digit KiCad stores, as after a rotation: a little more
        # than 45 degrees in one track, a little less in the other
        f'{track("STEPS", (20, 5), (25, 5), (25.5, 5.5), (25.499999, 6.2))}\n'
        f'{track("STEPS", (30, 5), (35, 5), (35.5, 5.5), (35.500001, 6.2))}\n)\n',
        encoding="utf-8",
    )
    (tmp_path / "b.kicad_pro").write_text('{"meta": {"version": 3}}', encoding="utf-8")

    def corners():
        out = tmp_path / "drc.json"
        command = ["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(out)]
        subprocess.run([*command, str(tmp_path / "b.kicad_pcb")], check=True, capture_output=True)
        found = json.loads(out.read_text(encoding="utf-8"))["violations"]
        hits = [v for v in found if v["type"] == "track_angle"]
        return sorted(net for net in ("SQUARE", "STEPS") if f"[{net}]" in str(hits))

    assert corners() == []
    DesignRuleCommands(board_with(tmp_path)).set_design_rules({"maxTraceBend": 45})
    assert corners() == ["SQUARE"]
