"""Finding footprints by wildcards, several words and sizes, closest first.

"L_4x4*" is what a caller writes for a 4 x 4 mm inductor, but the libraries spell
it "L_Bourns-SRN4018" and give "4.0x4.0x1.8mm" in the description. So a query
that no name contains is split into words, and a word that is a size is compared
with the size in the name, or in the footprint's description.
"""

import re
from pathlib import Path
from typing import Callable, List, NamedTuple, Optional, Tuple

_SIZE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s?(?:mm)?\s?x\s?(\d+(?:\.\d+)?)(?!\d)", re.I)
_METRIC = re.compile(r"_(\d{2})(\d{2})Metric")
_SIZE_WORD = re.compile(r"^(\d+(?:\.\d+)?)x(\d+(?:\.\d+)?)(?:x[\d.]+)?(?:mm)?$", re.I)
_TOLERANCE_MM = 0.15
# Reading the description means opening the file; more candidates than this are
# judged by their names alone.
_MAX_FILES = 3000

Size = Tuple[float, float]


class Match(NamedTuple):
    name: str
    #: Every word of the query was found.
    complete: bool
    size: Optional[Size]


def size_in_name(name: str) -> Optional[Size]:
    """Length and width in mm: ``R_1210_3225Metric`` is 3.2 x 2.5."""
    metric = _METRIC.search(name)
    if metric:
        return int(metric[1]) / 10, int(metric[2]) / 10
    sizes = [(float(a), float(b)) for a, b in _SIZE.findall(name)]
    # "2x03" in a pin header is a count of pins, not a size.
    sizes = [s for s in sizes if "." in name or min(s) >= 1]
    return sizes[0] if sizes else None


def size_in_file(path: Path) -> Optional[Size]:
    """The size a footprint's description gives, if it gives one."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(2000)
    except OSError:
        return None
    description = re.search(r'\(descr\s+"((?:[^"\\]|\\.)*)"', head)
    found = _SIZE.search(description[1]) if description else None
    return (float(found[1]), float(found[2])) if found else None


def _same_size(a: Size, b: Size) -> bool:
    return any(
        abs(a[0] - x) <= _TOLERANCE_MM and abs(a[1] - y) <= _TOLERANCE_MM
        for x, y in (b, (b[1], b[0]))
    )


def _has_word(name: str, word: str) -> bool:
    folded, word = name.casefold(), word.casefold()
    if len(word) > 2:
        return word in folded
    # "L" or "R" alone is a kind of part, not any letter of a name.
    return word in re.split(r"[_\-. ]", folded)


def rank(
    names: List[str], query: str, file_of: Optional[Callable[[str], Path]] = None
) -> List[Match]:
    """*names* that fit *query*, closest first; the best partial fits if none does."""
    literal = re.compile(".*".join(re.escape(p) for p in query.split("*")), re.IGNORECASE)
    core = query.strip("*").casefold()
    direct = [n for n in names if literal.search(n)]
    if direct:
        direct.sort(key=lambda n: (not n.casefold().startswith(core), len(n), n.casefold()))
        return [Match(n, True, size_in_name(n)) for n in direct]

    words = [w for w in re.split(r"[\s*_]+", query) if w]
    sizes = [(float(m[1]), float(m[2])) for m in map(_SIZE_WORD.match, words) if m]
    texts = [w for w in words if not _SIZE_WORD.match(w)]
    if not words:
        return []
    by_text = [(sum(_has_word(n, w) for w in texts), n) for n in names]
    if texts:
        by_text = [(hits, n) for hits, n in by_text if hits]
    read_files = file_of is not None and bool(sizes) and len(by_text) <= _MAX_FILES
    scored: List[Tuple[int, Match]] = []
    for hits, name in by_text:
        size = size_in_name(name)
        fits = bool(size and sizes) and all(_same_size(s, size) for s in sizes if size)
        if not fits and read_files and file_of is not None:
            described = size_in_file(file_of(name))
            if described and all(_same_size(s, described) for s in sizes):
                size, fits = described, True
        score = hits + (len(sizes) if fits else 0)
        if score:
            scored.append((score, Match(name, score == len(words), size)))
    if not scored:
        return []
    best = max(score for score, _match in scored)
    # A partial fit is worth showing only when more than half of the words fit.
    if best * 2 <= len(words):
        return []
    found = [m for score, m in scored if score == best]
    return sorted(found, key=lambda m: (len(m.name), m.name.casefold()))


def size_text(match: Match) -> str:
    """``3.2 x 2.5 mm`` when the name does not already spell it out."""
    if match.size is None or f"{match.size[0]:g}x" in match.name:
        return ""
    if re.search(rf"{match.size[0]:.1f}x", match.name):
        return ""
    return f"{match.size[0]:g} x {match.size[1]:g} mm"
