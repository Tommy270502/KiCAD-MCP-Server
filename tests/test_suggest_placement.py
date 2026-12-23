"""suggest_placement: what it answers without KiCad, and its unit handling.

The placement itself needs KiCad's polygons; test_real_pcbnew_matrix.py runs it.
"""

import pytest
from commands.board_layout import rotate
from commands.placement_optimizer import PlacementOptimizerCommands

pytestmark = pytest.mark.unit


class Host(PlacementOptimizerCommands):
    board = None


def test_no_board_returns_error():
    res = Host().suggest_placement({})
    assert res["success"] is False
    assert "No board" in res["message"]


@pytest.mark.parametrize(
    "x, y, deg, expected",
    [
        # Hand-computed with KiCad's RotatePoint (Y down, positive = CCW on screen).
        (20, 0, 90, (0, -20)),
        (20, 0, 180, (-20, 0)),
        (20, 0, 270, (0, 20)),
        (0, 20, 90, (20, 0)),
        (20, 0, 450, (0, -20)),
    ],
)
def test_rotate_matches_kicad_rotate_point(x, y, deg, expected):
    assert rotate(x, y, deg) == pytest.approx(expected, abs=1e-9)


@pytest.mark.parametrize("unit, side", [("mm", 25.4), ("mil", 1000), ("inch", 1)])
def test_resolve_outline_converts_units(unit, side):
    box = Host._opt_resolve_outline({"x1": 0, "y1": 0, "x2": side, "y2": side, "unit": unit})
    assert box == pytest.approx((0, 0, 25.4, 25.4))
