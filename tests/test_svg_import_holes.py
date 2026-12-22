"""import_svg_logo keeps holes open and says what it cannot draw.

Every outline used to become a filled polygon of its own, so a ring came out as a
disc and an "e" as a blob. KiCad's gr_poly has a single outline, so a hole is joined
to the shape around it by a slit of zero width. The slit is horizontal: that is what
KiCad's own fills use and the only kind (besides vertical) a Gerber region allows.
"""

import math
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands.svg_import import import_svg_to_pcb  # noqa: E402

pytestmark = pytest.mark.unit

BOARD = (
    '(kicad_pcb (version 20260206) (generator "t") (general (thickness 1.6)) (paper "A4")\n'
    '\t(layers (0 "F.Cu" signal) (2 "B.Cu" signal) (5 "F.SilkS" user) (25 "Edge.Cuts" user))\n)\n'
)

# 10 x 10 squares and what is inside them; the letters give the direction drawn.
OUTER = "M0 0H10V10H0Z"
SAME_WAY = "M3 3H7V7H3Z"
OTHER_WAY = "M3 3V7H7V3Z"
INNER_ISLAND = "M4 4H6V6H4Z"


def draw(tmp_path, body, attrs="", width=10, **options):
    """Import *body* at the board's origin; its first shapes are 10 units wide, so 1 unit = 1 mm."""
    svg = tmp_path / "logo.svg"
    svg.write_text(
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 20 20" {attrs}>{body}</svg>',
        encoding="utf-8",
    )
    board = tmp_path / "b.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    result = import_svg_to_pcb(str(board), str(svg), 0, 0, width, **options)
    return result, polygons(board)


def polygons(board):
    text = board.read_text(encoding="utf-8")
    return [
        [(float(x), float(y)) for x, y in re.findall(r"\(xy (\S+) (\S+)\)", block)]
        for block in text.split("(gr_poly")[1:]
    ]


def area(points):
    """Shoelace; a slit walked there and back adds nothing."""
    pairs = zip(points, points[1:] + points[:1])
    return abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in pairs)) / 2


def winding(points, x, y):
    """How often the outline goes round a point: 0 is outside for every fill rule."""
    turns = 0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        if (y1 <= y) != (y2 <= y) and x1 + (y - y1) * (x2 - x1) / (y2 - y1) > x:
            turns += 1 if y2 > y1 else -1
    return turns


def path(d, attrs=""):
    return f'<path d="{d}" {attrs}/>'


def test_a_hole_drawn_the_other_way_stays_open(tmp_path):
    result, (square,) = draw(tmp_path, path(OUTER + OTHER_WAY))
    assert result["success"] is True, result
    assert (result["polygon_count"], result["hole_count"]) == (1, 1)
    assert area(square) == pytest.approx(100 - 16)
    assert winding(square, 5, 5) == 0
    assert abs(winding(square, 1, 5)) == abs(winding(square, 9, 1)) == 1


def test_the_slit_is_horizontal(tmp_path):
    _, (square,) = draw(tmp_path, path(OUTER + OTHER_WAY))
    edges = list(zip(square, square[1:] + square[:1]))
    slits = [(a, b) for a, b in edges if (b, a) in edges]
    assert sorted(slits) == [((0.0, 3.0), (3.0, 3.0)), ((3.0, 3.0), (0.0, 3.0))]


def test_an_outline_drawn_the_same_way_is_no_hole(tmp_path):
    """The nonzero rule, SVG's default: the inner square is filled too."""
    result, squares = draw(tmp_path, path(OUTER + SAME_WAY))
    assert result["hole_count"] == 0
    assert [area(p) for p in squares] == [100]


@pytest.mark.parametrize(
    "attrs, group",
    [
        ('fill-rule="evenodd"', ""),
        ('style="fill:#000;fill-rule:evenodd"', ""),
        ("", 'fill-rule="evenodd"'),
        ('fill-rule="evenodd"', 'style="fill-rule: nonzero"'),
    ],
)
def test_the_even_odd_rule_ignores_the_direction(tmp_path, attrs, group):
    body = f"<g {group}>{path(OUTER + SAME_WAY, attrs)}</g>"
    result, (square,) = draw(tmp_path, body)
    assert result["hole_count"] == 1 and area(square) == pytest.approx(84)


def test_an_island_in_a_hole_is_drawn(tmp_path):
    result, shapes = draw(tmp_path, path(OUTER + SAME_WAY + INNER_ISLAND, 'fill-rule="evenodd"'))
    assert sorted(area(p) for p in shapes) == pytest.approx([4, 84])
    assert result["polygon_count"] == 2 and result["hole_count"] == 1


def test_several_holes_behind_each_other(tmp_path):
    """The second slit meets the first hole, not the outer edge."""
    holes = "M6 3V7H8V3Z M2 2V6H4V2Z M2 8V9H8V8Z"
    result, (square,) = draw(tmp_path, path(OUTER + holes))
    assert result["hole_count"] == 3
    assert ((4, 3), (6, 3)) in list(zip(square, square[1:]))
    assert area(square) == pytest.approx(100 - 8 - 8 - 6)
    assert [winding(square, *p) for p in [(3, 5), (7, 5), (5, 8.5)]] == [0, 0, 0]
    assert [abs(winding(square, *p)) for p in [(1, 5.5), (5, 5.5), (9, 5.5), (5, 1)]] == [1] * 4


def test_a_round_ring_moves_and_scales(tmp_path):
    ring = "M10 5A5 5 0 1 1 0 5A5 5 0 1 1 10 5Z M8 5A3 3 0 1 0 2 5A3 3 0 1 0 8 5Z"
    result, (shape,) = draw(tmp_path, f'<g transform="translate(3 4) scale(2)">{path(ring)}</g>')
    assert result["hole_count"] == 1
    # 40 straight pieces per circle, so a little less than the true ring
    assert area(shape) == pytest.approx(math.pi * (25 - 9), rel=0.01)
    assert winding(shape, 5, 5) == 0


def test_shapes_next_to_each_other_stay_apart(tmp_path):
    result, squares = draw(tmp_path, path("M0 0H4V4H0Z M6 0V4H10V0Z"))
    assert [area(p) for p in squares] == [16, 16] and result["hole_count"] == 0


def test_overlapping_outlines_of_a_letter_are_both_drawn(tmp_path):
    result, squares = draw(tmp_path, path("M0 0H6V6H0Z M4 2H10V4H4Z"))
    assert [area(p) for p in squares] == [36, 12]
    assert result["warnings"] == []


@pytest.mark.parametrize(
    "d, attrs", [("M0 0H6V6H0Z M4 2V4H10V2Z", ""), ("M0 0H6V6H0Z M4 2H10V4H4Z", "evenodd")]
)
def test_outlines_that_cut_into_each_other_are_reported(tmp_path, d, attrs):
    result, _ = draw(tmp_path, path(d, f'fill-rule="{attrs or "nonzero"}"'))
    assert result["success"] is True
    assert len(result["warnings"]) == 1 and "cross" in result["warnings"][0]


def test_outline_only_keeps_every_outline_without_slits(tmp_path):
    result, outlines = draw(tmp_path, path(OUTER + OTHER_WAY), filled=False, stroke_width=0.1)
    assert [area(p) for p in outlines] == [100, 16]
    assert result["hole_count"] == 0


@pytest.mark.parametrize(
    "line",
    [
        '<path d="M0 0H20V20" fill="none" stroke="#000" stroke-width="2"/>',
        '<path d="M0 0H20V20" style="fill:none;stroke:#000"/>',
        '<g fill="none" stroke="#000"><circle cx="15" cy="15" r="5"/></g>',
        '<line x1="0" y1="0" x2="20" y2="20" stroke="#000"/>',
    ],
)
def test_shapes_drawn_as_lines_are_left_out_and_reported(tmp_path, line):
    """Some marks are drawn like this; filling the space between its ends is no logo."""
    result, squares = draw(tmp_path, path(OUTER) + line)
    assert [area(p) for p in squares] == [100]
    (warning,) = result["warnings"]
    assert "1 shape" in warning and "outline" in warning


def test_a_logo_made_of_lines_only_is_refused(tmp_path):
    result, _ = draw(tmp_path, '<path d="M0 0H20V20" fill="none" stroke="#000"/>')
    assert result["success"] is False and "outline" in result["message"]
    assert (tmp_path / "b.kicad_pcb").read_text(encoding="utf-8") == BOARD


def test_lines_are_kept_when_only_outlines_are_wanted(tmp_path):
    line = '<path d="M0 0H10V10" fill="none" stroke="#000"/>'
    result, outlines = draw(tmp_path, line, filled=False, stroke_width=0.2)
    assert outlines == [[(0, 0), (10, 0), (10, 10)]] and result["warnings"] == []


def test_an_invisible_frame_is_left_out_without_a_word(tmp_path):
    """Icon files often hold one, to fix their size; it used to cover the whole icon."""
    frame = '<path d="M0 0H20V20H0Z" fill="none"/>'
    result, squares = draw(tmp_path, frame + path(OUTER))
    assert [area(p) for p in squares] == [100] and result["warnings"] == []


def test_a_style_sheet_in_the_file_is_reported(tmp_path):
    body = f'<style>.a{{fill-rule:evenodd}}</style>{path(OUTER + SAME_WAY, """class="a" """)}'
    result, _ = draw(tmp_path, body)
    assert len(result["warnings"]) == 1 and "<style>" in result["warnings"][0]


def test_hidden_layers_stay_hidden(tmp_path):
    body = path(OUTER) + f'<g style="display:none">{path("M0 0H20V20H0Z")}</g>'
    _, squares = draw(tmp_path, body)
    assert [area(p) for p in squares] == [100]


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="needs kicad-cli")
def test_kicad_plots_the_ring_as_one_region_with_a_cut_in(tmp_path):
    draw(tmp_path, path(OUTER + OTHER_WAY), layer="F.Cu")
    out = tmp_path / "g"
    subprocess.run(
        ["kicad-cli", "pcb", "export", "gerbers", "--layers", "F.Cu", "-o", str(out)]
        + [str(tmp_path / "b.kicad_pcb")],
        check=True,
        capture_output=True,
    )
    text = (out / "b-F_Cu.gtl").read_text(encoding="utf-8")
    (region,) = re.findall(r"G36\*(.*?)G37\*", text, re.DOTALL)
    points = [
        (int(x) / 1e6, -int(y) / 1e6) for x, y in re.findall(r"X(-?\d+)Y(-?\d+)D0[12]\*", region)
    ]
    assert area(points) == pytest.approx(84)
