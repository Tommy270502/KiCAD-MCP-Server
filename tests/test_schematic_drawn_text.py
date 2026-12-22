"""check_schematic_legibility measured on KiCad's own drawing of the sheet.

The estimate in schematic_text_metrics knows KiCad's stroke font only. A sheet
drawn with another default font has other widths, and "DNP" 0.09 mm above a net
label was reported as clean. These tests pin how the plotted SVG is read, which
object each drawn text belongs to, and how close two texts may come.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from commands.schematic_drawn_text import DrawnText, read_drawn_texts  # noqa: E402
from commands.schematic_legibility import check_legibility  # noqa: E402
from utils.kicad_cli import resolve_kicad_cli  # noqa: E402

from tests.test_schematic_legibility import field, sheet, symbol  # noqa: E402

needs_kicad = pytest.mark.skipif(resolve_kicad_cli() is None, reason="kicad-cli not installed")


# --- reading the SVG ----------------------------------------------------------
# Snippets as kicad-cli 10.0.6 writes them (shortened to a few points).

OUTLINE = """
<g style="fill:#840000; stroke:#840000; stroke-width:0.1524; stroke-opacity:1;">
<text x="104.2450" y="89.5350"
textLength="4.0" font-size="1.6933" lengthAdjust="spacingAndGlyphs"
text-anchor="middle" opacity="0" stroke-opacity="0">DNP</text>
<g class="stroked-text"><desc>DNP</desc>
<path style="fill:#840000; fill-opacity:1.0000; stroke:none;fill-rule:evenodd;"
d="M 102.2600,88.0900
106.2400,88.0900
106.2400,89.4400
Z" />
</g></g>
"""
STROKE = """
<g style="fill:none; stroke:#840000; stroke-width:0.2000; stroke-opacity:1;">
<text x="35.0000" y="11.6500"
textLength="1.4353" font-size="1.3333" lengthAdjust="spacingAndGlyphs"
text-anchor="start" opacity="0" stroke-opacity="0">L</text>
<g class="stroked-text"><desc>L</desc>
<path d="M35.0000 10.0000
L35.0000 11.0000
" />
<path d="M35.0000 11.0000
L35.7000 11.0000
" />
</g></g>
"""
ROTATED = """
<g transform="rotate(-90.000000 79.3963 49.7500)">
<text x="79.3963" y="49.7500"
textLength="3.5" font-size="2.6666" lengthAdjust="spacingAndGlyphs"
text-anchor="start" opacity="0" stroke-opacity="0">up</text>
</g><g class="stroked-text"><desc>up</desc>
<path style="fill:#840000; stroke:none;" d="M 77.6,46.3
79.7,49.7
Z" />
</g>
"""


def test_an_outline_font_text_is_measured_by_its_glyph_outlines():
    [t] = read_drawn_texts(OUTLINE)
    assert t.text == "DNP"
    assert t.box == pytest.approx((102.26, 88.09, 106.24, 89.44))
    assert t.size == pytest.approx(1.27, abs=0.001)  # font-size is in 3/4 mm
    assert t.vertical is False


def test_a_stroke_font_text_includes_half_its_pen():
    [t] = read_drawn_texts(STROKE)
    assert t.box == pytest.approx((34.9, 9.9, 35.8, 11.1))
    assert t.size == pytest.approx(1.0, abs=0.001)


def test_only_a_rotated_text_is_vertical():
    up, dnp = read_drawn_texts(ROTATED + OUTLINE)
    assert (up.text, up.vertical) == ("up", True)
    assert (dnp.text, dnp.vertical) == ("DNP", False)


def test_a_text_plotted_twice_is_one_text_with_two_copies():
    # KiCad plots every text of a symbol twice, labels and notes once.
    assert [(t.text, t.copies) for t in read_drawn_texts(OUTLINE * 2 + STROKE)] == [
        ("DNP", 2),
        ("L", 1),
    ]


def test_a_text_without_ink_is_left_out():
    blank = OUTLINE.replace(">DNP<", ">   <")
    blank = blank[: blank.index("<path")] + "</g></g>"
    assert read_drawn_texts(blank) == []


def test_drawn_text_is_named_as_it_reads():
    svg = OUTLINE.replace(">DNP<", ">A &amp; ~{RESET} &lt;1&gt;<")
    assert read_drawn_texts(svg)[0].text == "A & RESET <1>"


# --- the check, on hand-made drawings -----------------------------------------


def ink(text, x0, y0, x1, y1, size=1.27, vertical=False, copies=1):
    return DrawnText(text, (x0, y0, x1, y1), size, vertical, copies)


def problems(f, *drawn):
    return [(p["kind"], p["items"]) for p in check_legibility(f, drawn=list(drawn))["problems"]]


def label(text, x, y):
    return f'\n(label "{text}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (justify left)))'


def note(text, x, y):
    return f'\n(text "{text}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (justify left)))'


def value(text, x=102.0, y=101.0):
    return symbol("T:R", "R1", 100, 100, fields=[field("Value", text, x, y, justify="left")])


def test_a_value_almost_touching_a_label_is_reported(tmp_path):
    # A value just above a net label on a real sheet: 0.09 mm between the letters.
    f = sheet(tmp_path, value("DNP") + label("ANT_LB", 102, 103.2))
    drawn = ink("DNP", 102.3, 100.3, 106.2, 101.64), ink("ANT_LB", 102.3, 101.73, 110, 103.1)
    assert problems(f, *drawn) == [("texts too close", "R1.Value / label:ANT_LB")]


def test_lines_of_text_may_be_closer_than_words_in_a_line(tmp_path):
    # Real sheets put a value 0.2 mm above a reference and it reads fine; two texts
    # 0.2 mm apart in one line read as one word ("3V3" "100k" -> 3V3100k).
    f = sheet(tmp_path, value("DNP") + label("ANT_LB", 102, 103.2))
    a = ink("DNP", 102.3, 100.3, 106.2, 101.6)
    above = ink("ANT_LB", 102.3, 101.8, 110, 103.1)
    assert problems(f, a, above) == []
    beside = ink("ANT_LB", 106.4, 100.3, 114, 101.6)
    assert problems(f, a, beside) == [("texts too close", "R1.Value / label:ANT_LB")]
    apart = ink("ANT_LB", 106.6, 100.3, 114, 101.6)
    assert problems(f, a, apart) == []


def test_vertical_words_in_a_line_need_the_same_room(tmp_path):
    f = sheet(tmp_path, value("DNP") + label("ANT_LB", 102, 103.2))
    a = ink("DNP", 102.3, 97.0, 103.6, 101.0, vertical=True)
    b = ink("ANT_LB", 102.3, 101.2, 103.6, 108.0, vertical=True)
    assert problems(f, a, b) == [("texts too close", "R1.Value / label:ANT_LB")]
    side = ink("ANT_LB", 103.8, 97.0, 105.1, 104.0, vertical=True)
    assert problems(f, a, side) == []


def test_the_room_needed_follows_the_smaller_text(tmp_path):
    # A small tolerance under a value: 0.12 mm is little for 1.27 mm text and
    # plenty for 0.6 mm text.
    f = sheet(tmp_path, value("10k") + note("1%", 102, 103))
    big = ink("10k", 102.3, 100.3, 105.0, 101.6)
    small = ink("1%", 102.3, 101.72, 103.5, 102.32, size=0.6)
    assert problems(f, big, small) == []
    assert problems(f, big, small._replace(size=1.27)) == [
        ("texts too close", "R1.Value / text:1%")
    ]


def test_texts_that_only_meet_at_a_corner_are_fine(tmp_path):
    f = sheet(tmp_path, value("DNP") + label("ANT_LB", 107, 103))
    a = ink("DNP", 102.3, 100.3, 106.2, 101.6)
    corner = ink("ANT_LB", 106.25, 101.65, 114, 103.0)
    assert problems(f, a, corner) == []
    # A little past the corner still reads as two lines or two columns ...
    assert problems(f, a, ink("ANT_LB", 105.9, 101.65, 114, 103.0)) == []
    assert problems(f, a, ink("ANT_LB", 106.25, 101.3, 114, 102.7)) == []
    # ... until about a third of the text size lies next to the other text.
    assert problems(f, a, ink("ANT_LB", 105.7, 101.65, 114, 103.0)) == [
        ("texts too close", "R1.Value / label:ANT_LB")
    ]


def test_lines_of_one_note_belong_together(tmp_path):
    f = sheet(tmp_path, note("first line\\nsecond line", 50, 50) + label("CLK", 50, 53))
    first, second = ink("first line", 50, 48.0, 58, 49.4), ink("second line", 50, 49.5, 60, 50.9)
    assert problems(f, first, second) == []
    assert problems(f, first, second, ink("CLK", 50, 51.0, 53, 52.3)) == [
        ("texts too close", "label:CLK / text:first line")
    ]


def test_text_shrunk_out_of_sight_is_not_read(tmp_path):
    # Some authors hide pin numbers by making them 0.02 mm high.
    f = sheet(tmp_path, value("DNP"))
    tiny = ink("1", 103.0, 100.8, 103.02, 100.83, size=0.025)
    assert problems(f, ink("DNP", 102.3, 100.3, 106.2, 101.6), tiny) == []


def test_pin_numbers_and_names_are_checked_against_the_rest_of_the_sheet(tmp_path):
    # R1's pin 2 runs from (100, 103.81) up to the body at (100, 102.54); its number
    # stands on the left of that line.
    f = sheet(tmp_path, value("DNP") + label("NET", 95.6, 104.4))
    dnp = ink("DNP", 102.3, 100.3, 106.2, 101.6)
    number = ink("2", 98.6, 102.9, 99.9, 103.6, vertical=True, copies=2)
    assert problems(f, dnp, number, ink("NET", 95.6, 102.8, 98.5, 104.1)) == [
        ("texts too close", "label:NET / R1 pin 2")
    ]
    assert problems(f, dnp, number, ink("NET", 95.6, 102.8, 98.9, 104.1)) == [
        ("text over text", "label:NET / R1 pin 2")
    ]
    assert problems(f, dnp, number, ink("NET", 95.6, 102.8, 98.2, 104.1)) == []


# A chip whose two pin names run into each other: a fault of the library symbol.
LIB_U = """
  (symbol "T:U"
    (symbol "U_1_1" (rectangle (start -5 -5) (end 5 5))
      (pin input line (at -7.54 0 0) (length 2.54) (name "ENABLE") (number "1"))
      (pin input line (at 7.54 0 180) (length 2.54) (name "RESET") (number "2"))
      (pin input line (at 0 7.54 270) (length 2.54) (name "VDD") (number "3"))))
"""


def with_library(f, *symbols):
    f.write_text(f.read_text().replace("(lib_symbols", "(lib_symbols" + "".join(symbols)))
    return f


def test_pin_texts_that_collide_are_one_problem_of_the_library_symbol(tmp_path):
    placed = symbol("T:U", "U1", 100, 100) + symbol("T:U", "U2", 100, 150)
    f = with_library(sheet(tmp_path, placed), LIB_U)
    drawn = []
    for y in (0, 50):
        drawn += [
            ink("ENABLE", 95.5, 99.4 + y, 100.9, 100.6 + y, copies=2),
            ink("RESET", 100.7, 99.4 + y, 104.5, 100.6 + y, copies=2),
            ink("VDD", 99.4, 95.5 + y, 100.6, 99.3 + y, vertical=True, copies=2),
        ]
    assert problems(f, *drawn) == [
        ("pin texts collide in symbol", 'T:U (U1, U2): pin 1 "ENABLE" / pin 2 "RESET" and 1 more')
    ]


# KiCad's polarised capacitor writes its "+" as a text of the drawing; some
# libraries end such a text with a line break.
LIB_CP = """
  (symbol "T:CP"
    (symbol "CP_0_1" (rectangle (start -2.3 0.5) (end 2.3 1.0))
      (text "+\\n" (at -1.8 1.9 0) (effects (font (size 1.27 1.27)))))
    (symbol "CP_1_1"
      (pin passive line (at 0 3.81 270) (length 2.8) (name "~") (number "1"))
      (pin passive line (at 0 -3.81 90) (length 2.8) (name "~") (number "2"))))
"""


def test_a_text_of_the_symbols_drawing_belongs_to_the_symbol(tmp_path):
    f = with_library(sheet(tmp_path, symbol("T:CP", "C1", 100, 100)), LIB_CP)
    on_the_plate = ink("+", 97.7, 97.6, 98.7, 99.4, copies=2)
    assert problems(f, on_the_plate) == []
    f = with_library(sheet(tmp_path, symbol("T:CP", "C1", 100, 100) + label("IN", 95, 99)), LIB_CP)
    assert problems(f, on_the_plate, ink("IN", 95.8, 97.6, 97.6, 98.9)) == [
        ("texts too close", 'label:IN / C1 "+"')
    ]


def test_a_pins_alternate_name_belongs_to_the_pin(tmp_path):
    chip = symbol("T:U", "U1", 100, 100)[:-1] + '(pin "1" (alternate "GPIO12")))'
    f = with_library(sheet(tmp_path, chip + label("NET", 83, 100.6)), LIB_U)
    # Drawn over the chip's left edge: a pin's own text, so no text over body.
    assert problems(f, ink("GPIO12", 94.0, 99.4, 99.0, 100.6, copies=2)) == []
    beside_the_pin = ink("GPIO12", 86.0, 99.4, 91.0, 100.6, copies=2)
    assert problems(f, beside_the_pin, ink("NET", 83.0, 99.4, 85.9, 100.6)) == [
        ("texts too close", 'label:NET / U1 pin 1 "GPIO12"')
    ]


def test_inside_one_symbol_only_letters_that_touch_count(tmp_path):
    # KiCad's own op-amps have "+" and "V+" 0.21 mm apart; nobody misreads them.
    f = with_library(sheet(tmp_path, symbol("T:U", "U1", 100, 100)), LIB_U)
    enable = ink("ENABLE", 95.5, 99.4, 100.0, 100.6, copies=2)
    assert problems(f, enable, ink("RESET", 100.2, 99.4, 104.5, 100.6, copies=2)) == []
    assert problems(f, enable, ink("RESET", 100.1, 99.4, 104.5, 100.6, copies=2)) == [
        ("pin texts collide in symbol", 'T:U (U1): pin 1 "ENABLE" / pin 2 "RESET"')
    ]


@pytest.mark.parametrize(
    "box",
    [
        '(text_box "Power supply for the card, 5 V in" (at 50 50 0) (size 20 8) (effects))',
        # drawn from its lower right corner
        '(text_box "Power supply for the card, 5 V in" (at 70 58 0) (size -20 -8) (effects))',
        '(table (column_count 1) (cells (table_cell "Power supply for the card, 5 V in"'
        " (at 50 50 0) (size 20 8) (effects))))",
    ],
)
def test_the_wrapped_lines_of_a_text_box_belong_together(tmp_path, box):
    f = sheet(tmp_path, box + label("CLK", 71, 53))
    lines = [
        ink("Power supply for", 51, 51.0, 69, 52.6),
        ink("the card, 5 V in", 51, 52.7, 68.5, 54.2),
    ]
    assert problems(f, *lines) == []
    assert problems(f, *lines, ink("CLK", 69.1, 51.2, 72, 52.5)) == [
        ("texts too close", "label:CLK / text box:Power supply for the")
    ]


def test_a_text_kicad_draws_differently_is_found_by_its_place(tmp_path):
    # The file says ${PART}, the drawing says BC847: still R1's own value, so its
    # place across R1's outline is a field over its own body.
    f = sheet(tmp_path, value("${PART}", x=99, y=100))
    assert problems(f, ink("BC847", 99.0, 99.4, 104.0, 100.7)) == [
        ("field over own body", "R1.Value")
    ]


def test_a_text_nobody_claims_is_named_by_what_it_says(tmp_path):
    f = sheet(tmp_path, label("CLK", 50, 50))
    sheet_name = ink("Power supply", 53.1, 48.4, 62, 49.7)
    assert problems(f, ink("CLK", 50, 48.4, 53, 49.7), sheet_name) == [
        ("texts too close", 'label:CLK / "Power supply"')
    ]


def test_the_drawing_overrules_the_estimate(tmp_path):
    # Estimated for the stroke font this value runs into the label; drawn in a
    # narrower font it does not.
    f = sheet(tmp_path, value("WWWWWWWW") + label("CLK", 110, 101.6))
    assert [p["kind"] for p in check_legibility(f)["problems"]] == ["text over text"]
    narrow = ink("WWWWWWWW", 102.0, 100.3, 109.0, 101.6)
    assert problems(f, narrow, ink("CLK", 110.0, 100.3, 113.0, 101.6)) == []


def test_a_text_kicad_does_not_draw_is_not_on_the_sheet(tmp_path):
    f = sheet(tmp_path, value("DNP") + label("GHOST", 102, 101))
    assert problems(f, ink("DNP", 102.3, 100.3, 106.2, 101.6)) == []


def test_two_identical_labels_on_one_spot(tmp_path):
    f = sheet(tmp_path, label("CLK", 50, 50) + label("CLK", 50, 50))
    assert problems(f, ink("CLK", 50, 48.4, 53, 49.7, copies=2)) == [
        ("text over text", "label:CLK / label:CLK")
    ]


def test_a_symbols_text_drawn_twice_is_not_over_itself(tmp_path):
    f = sheet(tmp_path, value("DNP"))
    assert problems(f, ink("DNP", 102.3, 100.3, 106.2, 101.6, copies=2)) == []


def test_a_wire_through_drawn_letters(tmp_path):
    wire = "\n(wire (pts (xy 40 {y}) (xy 60 {y})))"
    letters = ink("CLK_g", 50, 48.0, 54, 49.8)
    own = sheet(tmp_path, label("CLK_g", 50, 50) + wire.format(y=49.75))
    assert problems(own, letters) == []  # a tail on the label's own wire
    through = sheet(tmp_path, label("CLK_g", 50, 50) + wire.format(y=49.5))
    assert problems(through, letters) == [("text over wire", "label:CLK_g")]


# --- the tool -----------------------------------------------------------------


def run_tool(path):
    from kicad_interface import KiCADInterface

    iface = KiCADInterface.__new__(KiCADInterface)
    return iface._handle_check_schematic_legibility({"schematicPath": str(path)})


REAL = """(kicad_sch (version 20250114) (generator "eeschema") (generator_version "9.0")
	(uuid "11111111-1111-4111-8111-111111111111") (paper "A4") (lib_symbols)
	(text "Do not populate" (exclude_from_sim no) (at 50 50 0)
		(effects (font (size 1.27 1.27)) (justify left bottom))
		(uuid "22222222-2222-4222-8222-222222222221"))
	(label "ANT_LB" (at 50 {y} 0)
		(effects (font (size 1.27 1.27)) (justify left bottom))
		(uuid "22222222-2222-4222-8222-222222222224"))
	(sheet_instances (path "/" (page "1"))))
"""


@needs_kicad
def test_the_tool_measures_on_kicads_drawing(tmp_path, tmp_path_factory, monkeypatch):
    # An empty config folder: KiCad's own default font, whatever this user set.
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path_factory.mktemp("kicad-config")))
    close, clear = tmp_path / "close.kicad_sch", tmp_path / "clear.kicad_sch"
    close.write_text(REAL.format(y=52.0), encoding="utf-8")
    clear.write_text(REAL.format(y=53.5), encoding="utf-8")
    r = run_tool(close)
    assert r["success"] and r["textMeasured"] == "drawn by KiCad"
    assert [(p["kind"], p["items"]) for p in r["problems"]] == [
        ("texts too close", "label:ANT_LB / text:Do not populate")
    ]
    assert run_tool(clear)["total"] == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["clear.kicad_sch", "close.kicad_sch"]


def test_without_kicad_cli_the_tool_estimates_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr("commands.schematic_drawn_text.resolve_kicad_cli", lambda: None)
    f = sheet(tmp_path, label("VDDA", 50, 50) + label("VDDA", 52, 50))
    r = run_tool(f)
    assert r["success"] and [p["kind"] for p in r["problems"]] == ["text over text"]
    assert r["textMeasured"].startswith("estimated")
    assert "kicad-cli" in r["textMeasured"]


def test_a_sheet_kicad_cannot_plot_is_estimated_too(tmp_path, monkeypatch):
    broken = tmp_path / "cli.sh"
    broken.write_text("#!/bin/sh\necho 'Failed to load schematic' >&2\nexit 3\n")
    broken.chmod(0o755)
    monkeypatch.setattr("commands.schematic_drawn_text.resolve_kicad_cli", lambda: str(broken))
    r = run_tool(sheet(tmp_path, label("VDDA", 50, 50)))
    assert r["success"] and r["total"] == 0
    assert "Failed to load schematic" in r["textMeasured"]
