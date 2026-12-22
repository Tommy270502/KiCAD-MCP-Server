"""The texts of a schematic sheet as KiCad draws them.

``schematic_text_metrics`` estimates a text's width for KiCad's stroke font. A
sheet drawn with another default font has other widths and heights, and a check
on estimates then misses texts that touch, or reports some that do not. KiCad's
own plot has the exact letters: every text is written as a hidden ``<text>``
(size and direction) followed by a ``stroked-text`` group with its words and the
paths that draw them.
"""

import html
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Dict, List, NamedTuple, Tuple

from commands.schematic_legibility import Box, display_text
from utils.kicad_cli import resolve_kicad_cli
from utils.subprocess_flags import windows_no_console_flags


class DrawnText(NamedTuple):
    """One drawn line of text."""

    text: str
    box: Box  # around the ink, sheet mm
    size: float  # text size setting, mm
    vertical: bool
    copies: int  # times plotted on this spot: once for a label or note, twice for a symbol's text


_PART = re.compile(
    r"stroke-width:(?P<pen>[\d.]+)"
    r'|<g transform="rotate\((?P<angle>-?[\d.]+)'
    r'|<text\b[^>]*?\bfont-size="(?P<size>[\d.]+)"'
    r'|<g class="stroked-text"><desc>(?P<text>.*?)</desc>(?P<ink>.*?)</g>',
    re.S,
)
_PATH = re.compile(r"<path\b([^>]*)>", re.S)
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")
_FONT_SIZE_TO_MM = 0.75  # KiCad writes 4/3 of the text size as font-size


def read_drawn_texts(svg: str) -> List[DrawnText]:
    """Every text of a KiCad schematic plot that leaves ink, in plotting order."""
    pen = angle = size = 0.0
    vertical = False
    found: Dict[Tuple[str, Tuple[float, ...]], DrawnText] = {}
    for part in _PART.finditer(svg):
        if part["pen"]:
            pen = float(part["pen"])
        elif part["angle"]:
            angle = float(part["angle"])
        elif part["size"]:
            size = float(part["size"]) * _FONT_SIZE_TO_MM
            vertical = round(angle) % 180 == 90
            angle = 0.0
        elif part["text"] is not None:
            xs: List[float] = []
            ys: List[float] = []
            for path in _PATH.findall(part["ink"]):
                # an outline font fills its glyphs, the stroke font draws them with a pen
                half_pen = 0.0 if "stroke:none" in path else pen / 2
                d = re.search(r'\bd="([^"]*)"', path)
                values = [float(v) for v in _NUMBER.findall(d[1])] if d else []
                for coords, axis in ((values[0::2], xs), (values[1::2], ys)):
                    axis += [v + o for v in coords for o in (-half_pen, half_pen)]
            if not xs:
                continue
            text = display_text(html.unescape(part["text"]))
            box = (min(xs), min(ys), max(xs), max(ys))
            key = (text, tuple(round(v, 2) for v in box))
            copies = found[key].copies + 1 if key in found else 1
            found[key] = DrawnText(text, box, size, vertical, copies)
    return list(found.values())


def plot_sheet(path: Path) -> Tuple[str, str]:
    """(SVG of the sheet without its frame, "") or ("", why it could not be plotted)."""
    cli = resolve_kicad_cli()
    if not cli:
        return "", "kicad-cli not found"
    reason = ""
    # The root sheet is page 1 unless its author renumbered the pages (or an old
    # kicad-cli has no --pages); then plot them all and take the root's.
    for pages in (["--pages", "1"], []):
        with tempfile.TemporaryDirectory(prefix="kicad-mcp-plot-") as out:
            command = [cli, "sch", "export", "svg", "--exclude-drawing-sheet"]
            command += ["--no-background-color", *pages, "--output", out, str(path)]
            try:
                run = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=120,
                    stdin=subprocess.DEVNULL,
                    creationflags=windows_no_console_flags(),
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                return "", f"kicad-cli could not plot the sheet: {e}"
            svg = Path(out) / f"{Path(path).stem}.svg"
            if run.returncode == 0 and svg.is_file():
                return svg.read_text(encoding="utf-8"), ""
            said = (run.stderr or run.stdout or "").strip().splitlines()
            reason = f"kicad-cli could not plot the sheet: {said[-1] if said else run.returncode}"
    return "", reason
