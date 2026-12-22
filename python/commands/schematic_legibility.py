"""Schematic legibility check: what a reader would trip over, not what ERC checks.

ERC and a netlist prove a sheet is connected; they say nothing about whether a
person can read it. This boxes (in sheet mm) every symbol body (from its library
graphics, rotated then mirrored as KiCad applies them), every visible reference
and value, every net/global/hierarchical label and every free text, and reports:

- text over text (a symbol's own fields included)
- text over another symbol's body
- a symbol's own field across a drawn line of its body (inside an IC's
  rectangle or beside a capacitor's plates is fine, whatever the body's size:
  KiCad's own Device:R puts its value inside the rectangle)
- body over body
- a wire through a text (a label's own wire only touches its edge)
- anything on the title block (KiCad's default drawing sheet) or outside the
  page frame
- a field stored at 180 degrees (drawn upside down; a free text is never: KiCad 10
  draws one at 180 as at 0, and at 270 as at 90)

Given the texts of KiCad's own plot (``schematic_drawn_text``) every text is
measured on its drawn letters, whatever the font, pin names and numbers and
visible custom fields join in, and two more things are reported:

- texts too close: in one line they read as one word ("3V3" "100k"), one above
  the other they touch at the tails
- pin texts that collide inside one symbol, which only its library can cure

Without a plot, texts are boxed by estimate. That model is calibrated against
renders of a released three-sheet design and lives in ``schematic_text_metrics``,
shared with the declutter and field-layout tools; a field's angle and
justification live in the symbol's frame and are carried through the symbol's
rotation, then its mirror.
"""

import math
import re
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

import sexpdata
from commands.schematic_paper import PAPER_DIMENSIONS_MM
from commands.schematic_text_metrics import LABEL_FLAG, text_height, text_width

S = sexpdata.Symbol
Box = Tuple[float, float, float, float]


class SheetText(NamedTuple):
    """A field, label, note or symbol text as the file describes it."""

    name: str
    box: Box  # estimated; for a pin text the pin's own line, for a text box its frame
    owner: Optional[str]  # the symbol it belongs to
    lines: Tuple[str, ...]  # its words, line by line
    part_of: str = ""  # the library symbol whose drawing it is part of


class Sheet(NamedTuple):
    page: Tuple[float, float]
    bodies: list
    texts: List[SheetText]
    upside: list
    wires: list
    more_fields: List[SheetText]  # visible fields other than reference and value
    symbol_texts: List[SheetText]  # pin numbers and names, and texts drawn on a symbol
    text_boxes: List[SheetText]  # and table cells; KiCad breaks their lines itself


def find(node, tag):
    return [c for c in node if isinstance(c, list) and c and c[0] == S(tag)]


def first(node, tag):
    f = find(node, tag)
    return f[0] if f else None


def at_of(node):
    a = first(node, "at")
    if not a:
        return 0.0, 0.0, 0.0
    vals = [float(v) for v in a[1:4]] + [0.0] * (3 - len(a[1:4]))
    return vals[0], vals[1], vals[2]


def text_size(node):
    eff = first(node, "effects")
    if eff:
        font = first(eff, "font")
        if font:
            sz = first(font, "size")
            if sz:
                return float(sz[1]), float(sz[2])
    return 1.27, 1.27


def hidden(node):
    eff = first(node, "effects")
    if eff:
        if S("hide") in eff:
            return True
        h = first(eff, "hide")
        if h and (len(h) == 1 or str(h[1]) == "yes"):
            return True
    h = first(node, "hide")
    return bool(h and (len(h) == 1 or str(h[1]) == "yes"))


def justify(node):
    eff = first(node, "effects")
    j = first(eff, "justify") if eff else None
    return {str(x) for x in j[1:]} if j else set()


# KiCad stores characters that have a meaning in its text formats as {name}
# escapes (EscapeString / UnescapeString): a net "VPP/MCLR" is saved as
# "VPP{slash}MCLR". Measured raw, that was 14 characters wide instead of 8.
_KICAD_ESCAPES = {
    "slash": "/",
    "backslash": "\\",
    "dblquote": '"',
    "quote": "'",
    "lt": "<",
    "gt": ">",
    "colon": ":",
    "tab": " ",
    "return": " ",
    "space": " ",
    "brace": "{",
}
_ESCAPE_RE = re.compile(r"\{(" + "|".join(_KICAD_ESCAPES) + r")\}")
# Overbar (~{RESET}), superscript (^{2}) and subscript (_{in}) markup: the braces
# and the marker are not drawn; the inner text is (KiCad's markup parser).
_MARKUP_RE = re.compile(r"[~^_]\{([^{}]*)\}")


def display_text(text):
    """The characters KiCad draws for a stored text: markup stripped, escapes decoded."""
    prev = None
    while prev != text:  # nested markup: ~{A_{1}}
        prev, text = text, _MARKUP_RE.sub(r"\1", text)
    return _ESCAPE_RE.sub(lambda m: _KICAD_ESCAPES[m.group(1)], text)


def block_box(x, y, angle, w, h, just):
    """Box of a w x h text block anchored at (x, y), laid out along its angle.

    Justification runs along the text's own direction (angle CCW, sheet y down):
    "left" grows along the text, "bottom" puts the block above its anchor in the
    text's own frame. At 90 degrees the block is h wide and w tall, "left" grows
    upward and "bottom" puts the block left of the anchor (measured on a KiCad
    10.0.8 SVG export of free texts at every justification).
    """
    a = math.radians(angle)
    ux, uy = round(math.cos(a)), -round(math.sin(a))  # along the text
    vx, vy = -uy, ux  # across it (top -> bottom for upright text)
    al = (0, w) if "left" in just else ((-w, 0) if "right" in just else (-w / 2, w / 2))
    ac = (-h, 0) if "bottom" in just else ((0, h) if "top" in just else (-h / 2, h / 2))
    xs = [x + ux * p + vx * q for p in al for q in ac]
    ys = [y + uy * p + vy * q for p in al for q in ac]
    return (min(xs), min(ys), max(xs), max(ys))


def text_box(x, y, angle, text, size, just, label=False, is_label=False):
    """Axis-aligned box of a text anchored at (x, y).

    label: has a flag outline (global/hierarchical); is_label: any net label.
    """
    w = text_width(display_text(text), size[0])
    h = text_height(size[1])
    if label:
        w += size[0] * LABEL_FLAG  # flag / shape around global & hierarchical labels
    horiz = int(round(angle)) % 180 == 0
    if not is_label:
        # Fields: KiCad draws a 180/270 field upright with the justification
        # flipped, which covers the same box.
        return block_box(x, y, angle, w, h, just)
    # Labels: anchor -> box along the text direction
    if "left" in just:
        a0, a1 = 0, w
    elif "right" in just:
        a0, a1 = -w, 0
    else:
        a0, a1 = -w / 2, w / 2
    if "bottom" in just:
        b0, b1 = -h, 0
    elif "top" in just:
        b0, b1 = 0, h
    else:
        b0, b1 = -h / 2, h / 2
    # KiCad applies justify in screen terms after rotation: a 180-degree label with
    # justify right runs left of its anchor, so horizontal boxes are not flipped.
    side = not label  # a local net label: text beside its wire whatever the justify
    off = 0.2 * size[1]  # gap between wire and text, ~0.25 mm at 1.27 (rendered text then
    #                      sits ~1.2 mm off the wire once the glyph's own bearing is added)
    if horiz:
        if side:  # drawn above its wire, not centred on it
            return (x + a0, y - h - off, x + a1, y - off)
        return (x + a0, y + b0, x + a1, y + b1)
    # Vertical text: "left" grows upward from the anchor, "right" downward.
    if "right" in just:
        y0, y1 = 0, w
    elif "left" in just:
        y0, y1 = -w, 0
    else:
        y0, y1 = -w / 2, w / 2
    if side:  # drawn left of its wire
        return (x - h - off, y + y0, x - off, y + y1)
    return (x - h / 2, y + y0, x + h / 2, y + y1)


def field_box(x, y, angle, text, size, just, sym_rot, mirror):
    """Box of a symbol field. KiCad stores a field's angle and justification in the
    symbol's own frame: the text box is laid out about its anchor with the field's
    angle, then carried through the symbol's rotation and mirror (KiCad then draws
    the text upright inside that same box). A 90-degree field on a 90-degree
    resistor is therefore horizontal on the sheet."""
    b = text_box(0.0, 0.0, angle, text, size, just)
    corners = [(b[0], b[1]), (b[2], b[1]), (b[0], b[3]), (b[2], b[3])]
    r = math.radians(sym_rot)
    out = []
    for cx, cy in corners:
        # sheet y-down -> math y-up, apply mirror, rotate CCW by the symbol angle, back
        qx, qy = cx, -cy
        rx = qx * math.cos(r) - qy * math.sin(r)
        ry = qx * math.sin(r) + qy * math.cos(r)
        # mirror after the rotation, as KiCad applies it (a rot 270 + mirror y
        # Q-DPAK has its drain on the left and its right-justified field growing right)
        if mirror == "y":
            rx = -rx
        elif mirror == "x":
            ry = -ry
        out.append((x + rx, y - ry))
    return (
        min(p[0] for p in out),
        min(p[1] for p in out),
        max(p[0] for p in out),
        max(p[1] for p in out),
    )


def lib_graphics(sym_def, unit, tags=("rectangle", "polyline", "circle", "arc", "bezier", "pin")):
    """The graphic items (and pins) of a lib symbol that draw for one unit."""
    for sub in find(sym_def, "symbol"):
        name = str(sub[1])
        m = re.search(r"_(\d+)_(\d+)$", name)
        if m and int(m.group(1)) not in (0, unit):
            continue
        for g in sub[2:]:
            if isinstance(g, list) and g and str(g[0]) in tags:
                yield g


def lib_segments(sym_def, unit, pins=True):
    """The drawn lines of a lib symbol for one unit, in lib coords (y up).

    A rectangle gives its four edges, a polyline its legs, a pin its stub, a
    circle a 16-gon and an arc its two chords through the mid point. These are
    what a field can be drawn across. The bbox alone is mostly empty on a small
    part: a reference tucked beside a capacitor's pin stub crosses the box but
    no line, and reads fine.

    pins=False gives the drawn body only: no pins, and no leg that ends on a
    pin's connection point either. Such a leg is a stub drawn as a line:
    ``power:GND`` draws its stub as a polyline from (0 0), where its
    zero-length pin is, and a wire would be drawn the same way.
    """
    segs = []
    ends = set()
    if not pins:
        for g in lib_graphics(sym_def, unit):
            if str(g[0]) == "pin":
                px, py, _a = at_of(g)
                ends.add((round(px, 4), round(py, 4)))

    def add(points, closed=False):
        pts = list(points)
        if closed and pts:
            pts.append(pts[0])
        for p, q in zip(pts, pts[1:]):
            on_pin = {(round(p[0], 4), round(p[1], 4)), (round(q[0], 4), round(q[1], 4))} & ends
            if not on_pin:
                segs.append((p, q))

    for g in lib_graphics(sym_def, unit):
        tag = str(g[0])
        if tag == "rectangle":
            s, e = first(g, "start"), first(g, "end")
            x0, y0, x1, y1 = float(s[1]), float(s[2]), float(e[1]), float(e[2])
            add([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], closed=True)
        elif tag in ("polyline", "bezier"):
            p = first(g, "pts")
            add([(float(xy[1]), float(xy[2])) for xy in (find(p, "xy") if p else [])])
        elif tag == "circle":
            c = first(g, "center")
            r = float(first(g, "radius")[1])
            cx, cy = float(c[1]), float(c[2])
            add(
                [
                    (cx + r * math.cos(k * math.pi / 8), cy + r * math.sin(k * math.pi / 8))
                    for k in range(16)
                ],
                closed=True,
            )
        elif tag == "arc":
            add(
                [
                    (float(p[1]), float(p[2]))
                    for p in (first(g, k) for k in ("start", "mid", "end"))
                    if p
                ]
            )
        elif tag == "pin" and pins:
            segs += pin_segment(g)
    return segs


def pin_segment(pin):
    """A lib pin's line: from its connection point to the body."""
    x, y, a = at_of(pin)
    ln = float(first(pin, "length")[1]) if first(pin, "length") else 2.54
    end = (x + ln * math.cos(math.radians(a)), y + ln * math.sin(math.radians(a)))
    return [((x, y), end)]


def lib_bbox(sym_def, unit, pins=True):
    """Local bbox (lib coords, y up) of a lib symbol's graphics for one unit.

    pins=False leaves the pin stubs out: the drawn body only. A resistor's box with
    its stubs is twice as long as the rectangle, and text or a power symbol in the
    empty space beside a stub is not over the part."""
    xs, ys = [], []

    def pts(node):
        tag = str(node[0])
        if tag in ("rectangle",):
            for k in ("start", "end"):
                p = first(node, k)
                xs.append(float(p[1]))
                ys.append(float(p[2]))
        elif tag in ("polyline", "bezier"):
            p = first(node, "pts")
            for xy in find(p, "xy") if p else []:
                xs.append(float(xy[1]))
                ys.append(float(xy[2]))
        elif tag == "circle":
            c = first(node, "center")
            r = float(first(node, "radius")[1])
            xs.extend([float(c[1]) - r, float(c[1]) + r])
            ys.extend([float(c[2]) - r, float(c[2]) + r])
        elif tag == "arc":
            for k in ("start", "mid", "end"):
                p = first(node, k)
                if p:
                    xs.append(float(p[1]))
                    ys.append(float(p[2]))
        elif tag == "pin" and pins:
            x, y, a = at_of(node)
            ln = float(first(node, "length")[1]) if first(node, "length") else 2.54
            xs.extend([x, x + ln * math.cos(math.radians(a))])
            ys.extend([y, y + ln * math.sin(math.radians(a))])

    for g in lib_graphics(sym_def, unit):
        pts(g)
    if not xs:
        return None
    return min(xs), min(ys), max(xs), max(ys)


def place_point(px, py, x, y, rot, mirror):
    """A lib point (y up) onto the sheet (y down): rotate CCW, then mirror, as KiCad does."""
    r = math.radians(rot)
    qx = px * math.cos(r) - py * math.sin(r)
    qy = px * math.sin(r) + py * math.cos(r)
    if mirror == "y":
        qx = -qx
    elif mirror == "x":
        qy = -qy
    return (x + qx, y - qy)


def place_box(lb, x, y, rot, mirror):
    corners = [(lb[0], lb[1]), (lb[2], lb[1]), (lb[0], lb[3]), (lb[2], lb[3])]
    out = [place_point(px, py, x, y, rot, mirror) for px, py in corners]
    return (
        min(p[0] for p in out),
        min(p[1] for p in out),
        max(p[0] for p in out),
        max(p[1] for p in out),
    )


def place_segments(segs, x, y, rot, mirror):
    return [
        (place_point(*p, x, y, rot, mirror), place_point(*q, x, y, rot, mirror)) for p, q in segs
    ]


def overlap(a, b, pad=0.0):
    return a[0] < b[2] - pad and b[0] < a[2] - pad and a[1] < b[3] - pad and b[1] < a[3] - pad


def segment_crosses_box(seg, box):
    """True when the segment has a run strictly inside the box (Liang-Barsky)."""
    (x0, y0), (x1, y1) = seg
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - box[0]), (dx, box[2] - x0), (-dy, y0 - box[1]), (dy, box[3] - y0)):
        if p == 0:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
    return t0 < t1


def segments_cross(s, t, eps=1e-9):
    """True when two segments cross each other's middle (touching ends do not count)."""
    (ax, ay), (bx, by) = s
    (cx, cy), (dx, dy) = t

    def side(px, py, qx, qy, rx, ry):
        v = (qx - px) * (ry - py) - (qy - py) * (rx - px)
        return 0 if abs(v) <= eps else (1 if v > 0 else -1)

    return side(cx, cy, dx, dy, ax, ay) * side(cx, cy, dx, dy, bx, by) < 0 and (
        side(ax, ay, bx, by, cx, cy) * side(ax, ay, bx, by, dx, dy) < 0
    )


def segments_box(segs):
    xs = [p[0] for s in segs for p in s]
    ys = [p[1] for s in segs for p in s]
    return (min(xs), min(ys), max(xs), max(ys))


def bodies_overlap(a, b):
    """Two drawn bodies (segments, stubs left out) are on top of each other when a
    line of one crosses a line of the other, or one lies inside the other's box
    (a part dropped inside an IC's outline crosses none of its lines)."""
    if not a or not b:
        return False
    ba, bb = segments_box(a), segments_box(b)
    if not overlap(ba, bb):
        return False

    def inside(i, o):
        return o[0] <= i[0] and o[1] <= i[1] and i[2] <= o[2] and i[3] <= o[3]

    if inside(ba, bb) or inside(bb, ba):
        return True
    return any(segments_cross(s, t) for s in a for t in b)


def collect(path):
    data = sexpdata.loads(Path(path).read_text(encoding="utf-8"))
    paper = first(data, "paper")
    name = str(paper[1]) if paper else "A4"
    if name == "User" and len(paper) >= 4:
        pw, ph = float(paper[2]), float(paper[3])
    else:
        pw, ph = PAPER_DIMENSIONS_MM.get(name, PAPER_DIMENSIONS_MM["A4"])
    if paper and S("portrait") in paper:
        pw, ph = ph, pw
    libs = {}
    ls = first(data, "lib_symbols")
    for sd in find(ls, "symbol") if ls else []:
        libs[str(sd[1])] = sd
    bodies, texts, upside, more_fields, symbol_texts = [], [], [], [], []
    for sym in find(data, "symbol"):
        lid = first(sym, "lib_name") or first(sym, "lib_id")
        name = str(lid[1]) if lid else ""
        x, y, rot = at_of(sym)
        unit = int(first(sym, "unit")[1]) if first(sym, "unit") else 1
        mir = first(sym, "mirror")
        mirror = str(mir[1]) if mir else None
        ref = ""
        for prop in find(sym, "property"):
            if str(prop[1]) == "Reference":
                ref = str(prop[2])
        sd = libs.get(name)
        if sd is not None:
            lb = lib_bbox(sd, unit)
            if lb:
                segs = place_segments(lib_segments(sd, unit), x, y, rot, mirror)
                core = lib_bbox(sd, unit, pins=False)
                core_box = place_box(core, x, y, rot, mirror) if core else None
                drawn = place_segments(lib_segments(sd, unit, pins=False), x, y, rot, mirror)
                bodies.append((ref, place_box(lb, x, y, rot, mirror), segs, core_box, drawn))
            part_of = str(first(sym, "lib_id")[1])
            alternates = {str(p[1]): first(p, "alternate") for p in find(sym, "pin")}
            for pin in lib_graphics(sd, unit, tags=("pin",)):
                box = segments_box(place_segments(pin_segment(pin), x, y, rot, mirror))
                number = str(first(pin, "number")[1])
                called = display_text(str((alternates.get(number) or first(pin, "name"))[1]))
                for name, words in (
                    (f"pin {number}", number),
                    (f'pin {number} "{called}"', called),
                ):
                    symbol_texts.append(SheetText(f"{ref} {name}", box, ref, (words,), part_of))
            for drawn in lib_graphics(sd, unit, tags=("text",)):
                tx, ty, _angle = at_of(drawn)
                lines = tuple(display_text(str(drawn[1])).split("\n"))
                spot = place_point(tx, ty, x, y, rot, mirror)
                symbol_texts.append(
                    SheetText(f'{ref} "{lines[0]}"', (*spot, *spot), ref, lines, part_of)
                )
        for prop in find(sym, "property"):
            if hidden(prop) or not str(prop[2]):
                continue
            px, py, pa = at_of(prop)
            words = str(prop[2])
            box = field_box(px, py, pa, words, text_size(prop), justify(prop), rot, mirror)
            lines = tuple(display_text(words).split("\n"))
            text = SheetText(f"{ref}.{prop[1]}", box, ref, lines)
            if str(prop[1]) not in ("Reference", "Value"):
                more_fields.append(text)
                continue
            texts.append(text)
            if int(round(pa)) % 360 == 180:
                # seen on a 180-degree resistor: a field stored at 180 is drawn upside
                # down (270 on a 90-degree part renders upright, so only 180 is flagged)
                upside.append((f"{ref}.{prop[1]}", (px - 1, py - 1, px + 1, py + 1)))
    for tag in ("label", "global_label", "hierarchical_label"):
        for lab in find(data, tag):
            x, y, a = at_of(lab)
            texts.append(
                SheetText(
                    f"{tag[:-6] or 'label'}:{lab[1]}",
                    text_box(
                        x,
                        y,
                        a,
                        str(lab[1]),
                        text_size(lab),
                        justify(lab),
                        label=tag != "label",
                        is_label=True,
                    ),
                    None,
                    (display_text(str(lab[1])),),
                )
            )
    for t in find(data, "text"):
        x, y, a = at_of(t)
        lines = display_text(str(t[1])).split("\n")
        size = text_size(t)
        # The block: as wide as its longest line, as tall as all its lines. KiCad
        # anchors multi-line text by its block (bottom-justified text grows upward)
        # and lays the block out along the text's angle: a note at 90 degrees runs
        # bottom to top. KiCad 10 draws a free text at 180 exactly as at 0, and at
        # 270 as at 90, same justification (measured on its SVG export).
        w = text_width(max(lines, key=len), size[0])
        line_h = size[1] * 1.35
        h = (len(lines) - 1) * line_h + size[1]
        box = block_box(x, y, int(round(a)) % 180, w, h, justify(t))
        texts.append(SheetText(f"text:{lines[0][:20]}", box, None, tuple(lines)))
    text_boxes = []
    frames = find(data, "text_box")
    for table in find(data, "table"):
        frames += find(first(table, "cells") or [], "table_cell")
    for t in frames:
        x, y, _angle = at_of(t)
        width, height = (float(v) for v in first(t, "size")[1:3])  # negative if drawn leftwards
        words = " ".join(display_text(str(t[1])).split())
        frame = (min(x, x + width), min(y, y + height), max(x, x + width), max(y, y + height))
        text_boxes.append(SheetText(f"text box:{words[:20]}", frame, None, (words,)))
    wires = []
    for w in find(data, "wire"):
        pts = first(w, "pts")
        xy = [(float(q[1]), float(q[2])) for q in find(pts, "xy")] if pts else []
        wires += list(zip(xy, xy[1:]))
    return Sheet((pw, ph), bodies, texts, upside, wires, more_fields, symbol_texts, text_boxes)


class PlacedText(NamedTuple):
    """One line of text where a reader sees it."""

    name: str
    box: Box
    owner: Optional[str]
    item: int  # lines of one note share it
    size: float = 0.0  # 0: estimated box, size and direction not used
    vertical: bool = False
    part_of: str = ""  # the library symbol whose drawing it is part of


# How near two drawn texts may come, as a share of the smaller one's size. In one
# line a gap below this reads as no gap ("3V3" "100k"); a text above another one is
# fine until the letters' tails touch. Judged on crops of KiCad's demo sheets.
WORD_GAP, LINE_GAP = 0.2, 0.12
# Texts stand next to each other when at least this share of the size does.
NEXT_TO = 0.3
# Smaller text is not there to be read (authors hide pin numbers at 0.02 mm).
READABLE_MM = 0.5
# A drawn text this far from where the file puts it is another object's text.
REACH_MM = 5.0


def box_gap(a, b):
    """Clear distance between two boxes, 0 when they touch or overlap."""
    return math.hypot(max(a[0] - b[2], b[0] - a[2], 0), max(a[1] - b[3], b[1] - a[3], 0))


def identify(drawn: Sequence[Any], sheet: Sheet) -> List[PlacedText]:
    """Say which object each text of KiCad's plot belongs to.

    The plot names no objects, so a text is known by its words and its place: each
    line of a field, label or note takes the nearest drawing of its words, then the
    texts of a symbol's drawing (pin numbers and names) take theirs, then a text box
    the lines in its frame. A field whose words are not drawn (a text variable,
    another instance's reference) takes the unclaimed text on its spot. What is left
    (sheet names) is named by what it says. A text KiCad did not draw is not on the
    sheet.
    """
    own = sheet.texts + sheet.more_fields
    items = own + sheet.symbol_texts + sheet.text_boxes
    by_words: Dict[str, List[int]] = {}
    for d, text in enumerate(drawn):
        by_words.setdefault(text.text, []).append(d)
    left = [text.copies for text in drawn]
    claims: List[Tuple[int, int]] = []  # (item, drawn text)
    found = set()

    def claim(lines, candidates_of, reach):
        pairs = []
        for i, line in lines:
            box = items[i].box
            centre = (box[0] + box[2], box[1] + box[3])
            for d in candidates_of(line):
                other = drawn[d].box
                gap = box_gap(box, other)
                if gap <= reach:
                    away = math.dist(centre, (other[0] + other[2], other[1] + other[3]))
                    pairs.append((gap, away, i, line, d))
        for _gap, _away, i, line, d in sorted(pairs):
            # A symbol's texts are plotted twice, a label or note once: two equal
            # labels on one spot are two copies, a value on its own is not.
            uses = 2 if items[i].owner else 1
            if (i, line) in found or left[d] <= 0 or left[d] < min(uses, drawn[d].copies):
                continue
            left[d] -= uses
            found.add((i, line))
            claims.append((i, d))

    def lines_of(first_item, some):
        return [
            (first_item + k, line)
            for k, item in enumerate(some)
            for line in item.lines
            if line.strip()
        ]

    def unclaimed():
        return [d for d, text in enumerate(drawn) if left[d] == text.copies]

    def same_words(line):
        return by_words.get(line, ())

    claim(lines_of(0, own), same_words, REACH_MM)
    claim(lines_of(len(own), sheet.symbol_texts), same_words, REACH_MM)
    for i, words in lines_of(len(items) - len(sheet.text_boxes), sheet.text_boxes):
        x0, y0, x1, y1 = items[i].box
        for d in unclaimed():
            box = drawn[d].box
            inside = x0 < (box[0] + box[2]) / 2 < x1 and y0 < (box[1] + box[3]) / 2 < y1
            if inside and " ".join(drawn[d].text.split()) in words:
                left[d] = 0
                claims.append((i, d))
    rest = unclaimed()
    claim([e for e in lines_of(0, own) if e not in found], lambda _line: rest, 0.0)

    placed = [
        PlacedText(
            items[i].name,
            drawn[d].box,
            items[i].owner,
            i,
            drawn[d].size,
            drawn[d].vertical,
            items[i].part_of,
        )
        for i, d in sorted(claims)
    ]
    claimed = {d for _i, d in claims}
    for d, text in enumerate(drawn):
        if d not in claimed:
            name = f'"{text.text[:20]}"'
            placed.append(
                PlacedText(name, text.box, None, len(items) + d, text.size, text.vertical)
            )
    return [text for text in placed if text.size >= READABLE_MM]


def too_close(a: PlacedText, b: PlacedText) -> bool:
    """True when a reader takes two drawn texts for one, or their letters touch."""
    dx = max(a.box[0] - b.box[2], b.box[0] - a.box[2])
    dy = max(a.box[1] - b.box[3], b.box[1] - a.box[3])
    size = min(a.size, b.size)
    if min(dx, dy) > -NEXT_TO * size:  # only their corners meet
        return False
    beside = dx > dy
    in_line = not (a.vertical and b.vertical) if beside else a.vertical or b.vertical
    if a.part_of and a.owner == b.owner:
        # KiCad's own op-amps have "+" and "V+" 0.21 mm apart and nobody misreads
        # them: inside one symbol only letters that touch count.
        in_line = False
    return max(dx, dy) < size * (WORD_GAP if in_line else LINE_GAP)


def text_pairs(texts: List[PlacedText]) -> List[Tuple[str, PlacedText, PlacedText]]:
    """("text over text" or "texts too close", a, b) for each such pair of objects."""
    reach = WORD_GAP * max((t.size for t in texts), default=0.0)
    order = sorted(range(len(texts)), key=lambda i: texts[i].box[0])
    pairs = []
    for n, i in enumerate(order):
        for j in order[n + 1 :]:
            if texts[j].box[0] > texts[i].box[2] + reach:
                break
            a, b = texts[min(i, j)], texts[max(i, j)]
            if a.item == b.item:
                continue
            # a symbol's own fields count too: a value drawn over its own reference
            # is as unreadable as one drawn over a neighbour's
            if overlap(a.box, b.box, pad=0.15):
                pairs.append((min(i, j), max(i, j), "text over text"))
            elif a.size and b.size and too_close(a, b):
                pairs.append((min(i, j), max(i, j), "texts too close"))
    return [(kind, texts[i], texts[j]) for i, j, kind in sorted(pairs)]


def check(path, drawn: Optional[Sequence[Any]] = None):
    sheet = collect(path)
    (pw, ph), bodies, wires = sheet.page, sheet.bodies, sheet.wires
    if drawn is None:
        texts = [PlacedText(t.name, t.box, t.owner, i) for i, t in enumerate(sheet.texts)]
    else:
        texts = identify(drawn, sheet)
    # A line that only touches a text's edge is not across it. An estimated box has
    # room around the letters, a drawn one ends at their ink.
    edge = 0.3 if drawn is None else 0.1
    frame = (10, 10, pw - 10, ph - 10)
    # KiCad's default drawing sheet: the title block's top-left corner is at
    # (pw - 120, ph - 44) on every paper size, and it runs to the frame (lines
    # measured on kicad-cli SVG exports of an A4 and an A3 sheet).
    title = (pw - 120, ph - 44, pw - 10, ph - 10)
    problems = [("upside down", n, b) for n, b in sheet.upside]
    seen = set()

    def report(kind, name, box, *key):
        """Add a problem once per object, not once per line of a note."""
        if (kind, *key) not in seen:
            seen.add((kind, *key))
            problems.append((kind, name, box))

    # The texts of a symbol's drawing lie on its body by design; they are only
    # compared with other texts.
    placed = [t for t in texts if not t.part_of]
    for n, box in [(b[0], b[1]) for b in bodies] + [(t.name, t.box) for t in placed]:
        if overlap(box, title):
            report("on title block", n, box, n, box)
        if box[0] < frame[0] or box[1] < frame[1] or box[2] > frame[2] or box[3] > frame[3]:
            report("outside frame", n, box, n, box)
    in_symbol: Dict[str, Dict[str, List[Tuple[PlacedText, PlacedText]]]] = {}
    for kind, a, b in text_pairs(texts):
        if a.part_of and b.part_of and a.owner and a.owner == b.owner:
            in_symbol.setdefault(a.part_of, {}).setdefault(a.owner, []).append((a, b))
        else:
            report(kind, f"{a.name} / {b.name}", a.box, a.item, b.item)
    for part_of, by_ref in in_symbol.items():
        refs = list(by_ref)
        pairs = by_ref[refs[0]]
        names = " / ".join(t.name[len(refs[0]) + 1 :] for t in pairs[0])
        others = f" and {len(pairs) - 1} more" if len(pairs) > 1 else ""
        placed_as = ", ".join(refs[:4]) + (f" and {len(refs) - 4} more" if len(refs) > 4 else "")
        name = f"{part_of} ({placed_as}): {names}{others}"
        report("pin texts collide in symbol", name, pairs[0][0].box, part_of)
    for text in placed:
        n, tb, owner = text.name, text.box, text.owner
        ib = (tb[0] + edge, tb[1] + edge, tb[2] - edge, tb[3] - edge)
        for k, (bn, _bb, bs, core, _d) in enumerate(bodies):
            crosses = (
                ib[0] < ib[2] and ib[1] < ib[3] and any(segment_crosses_box(s, ib) for s in bs)
            )
            if bn == owner:
                # A symbol's own field may sit inside its body (an IC's name;
                # Device:R's value at (0 0 90) inside its rectangle) or beside
                # it (a reference tucked next to a capacitor's pin stub), but
                # not across a drawn line of it: a value through the plates, a
                # name across the outline. Tested against the lines, not the
                # body's box: the box of a small part is mostly empty, and
                # box-based rules reported 74 stock parts on KiCad's StickHub
                # demo alone.
                if crosses:
                    report("field over own body", n, tb, text.item, k)
                continue
            # Another symbol: the same test on its drawn lines (pin stubs included,
            # since text across a stub is drawn over it), plus text centred inside
            # its outline. Its box with the stubs is mostly empty space beside the
            # pins: on KiCad's StickHub demo all 14 box-based reports were text
            # clearing a neighbour's stub, none visible on the render.
            cx, cy = (tb[0] + tb[2]) / 2, (tb[1] + tb[3]) / 2
            inside = core is not None and core[0] < cx < core[2] and core[1] < cy < core[3]
            if crosses or inside:
                report("text over body", f"{n} / {bn}", tb, text.item, k)
    for text in placed:
        # a wire through the middle of a text (not one that only touches its edge,
        # as a label's own wire does)
        tb = text.box
        ib = (tb[0] + edge, tb[1] + edge, tb[2] - edge, tb[3] - edge)
        if ib[0] >= ib[2] or ib[1] >= ib[3]:
            continue
        for (ax, ay), (bx, by) in wires:
            if ax == bx and ib[0] < ax < ib[2] and min(ay, by) < ib[3] and max(ay, by) > ib[1]:
                report("text over wire", text.name, tb, text.item)
                break
            if ay == by and ib[1] < ay < ib[3] and min(ax, bx) < ib[2] and max(ax, bx) > ib[0]:
                report("text over wire", text.name, tb, text.item)
                break
    for i in range(len(bodies)):
        for j in range(i + 1, len(bodies)):
            # Drawn bodies only, compared line by line: two parts whose stubs meet
            # (a wire-less connection, a power symbol on a pin end) are not on top
            # of each other. Box overlap was not enough: power:GND draws its stub
            # as a line from its pin, so its box starts on the pin end, inside an
            # LED's box (its light arrows reach past the cathode's pin end) or a
            # wire pad's (its pin is in the middle of its outline).
            if bodies_overlap(bodies[i][4], bodies[j][4]):
                problems.append(
                    ("body over body", f"{bodies[i][0]} / {bodies[j][0]}", bodies[i][1])
                )
    return (pw, ph), problems


def check_legibility(path, max_problems=200, drawn: Optional[Sequence[Any]] = None):
    """Run the check on one sheet; returns counts by kind and each problem's box.

    drawn: the texts of KiCad's plot of this sheet (read_drawn_texts); without
    them the texts' boxes are estimated.
    """
    from collections import Counter

    page, problems = check(path, drawn)
    return {
        "page": {"width": page[0], "height": page[1]},
        "total": len(problems),
        "counts": dict(Counter(p[0] for p in problems)),
        "problems": [
            {
                "kind": k,
                "items": n,
                "box": {
                    "x0": round(b[0], 2),
                    "y0": round(b[1], 2),
                    "x1": round(b[2], 2),
                    "y1": round(b[3], 2),
                },
            }
            for k, n, b in problems[:max_problems]
        ],
    }
