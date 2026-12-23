"""Find parts in the local JLCPCB catalogue by what they are, not by how they are spelled.

A search text is read into a :class:`~commands.part_values.Spec`. The full-text
index delivers every row that has the value in one of its spellings; the rows are
then read the same way and compared as numbers. What a row misses (dielectric,
tolerance, a lower voltage ...) is kept per row, so relaxing a search that finds
nothing costs no second query.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple

from commands import part_values as pv
from commands.part_values import Spec

logger = logging.getLogger("kicad_interface")

#: JLCPCB's loading fee for one Extended part number in one order.
EXTENDED_FEE_USD = 3.0
TIERS = ("Basic", "Preferred", "Extended")

#: Rows read per search. A search text with a value stays far below it.
MAX_ROWS = 12000

_KIND_TEXT = {
    "R": '"resistor"*',
    "C": '"capacitor"*',
    "L": '"inductor"*',
    "FB": '"ferrite"*',
    "Y": '"crystals"',
}

#: What may be given up when nothing matches, in this order; voltage last.
RELAX = ("dielectric", "tolerance", "power", "current", "voltage")


# --------------------------------------------------------------------------- #
# One part
# --------------------------------------------------------------------------- #


def price_breaks(part: Dict[str, Any]) -> List[Tuple[int, float]]:
    raw = part.get("price_breaks")
    if raw is None:
        try:
            raw = json.loads(part.get("price_json") or "[]")
        except ValueError:
            raw = []
    out = []
    for item in raw if isinstance(raw, list) else []:
        try:
            out.append((int(item.get("qty") or 1), float(item["price"])))
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return sorted(out)


def price_at(part: Dict[str, Any], quantity: int = 1) -> Optional[float]:
    """Unit price in USD when *quantity* pieces are bought; None when not known."""
    breaks = price_breaks(part)
    if not breaks:
        return None
    price = breaks[0][1]
    for start, value in breaks:
        if quantity >= start:
            price = value
    return price


def tier(part: Dict[str, Any]) -> int:
    name = str(part.get("library_type") or "Extended")
    return TIERS.index(name) if name in TIERS else 2


def fee(part: Dict[str, Any]) -> float:
    return EXTENDED_FEE_USD if tier(part) == 2 else 0.0


def stock_of(part: Dict[str, Any]) -> int:
    try:
        return int(part.get("stock") or 0)
    except (TypeError, ValueError):
        return 0


def rank(part: Dict[str, Any], quantity: int = 1) -> Tuple[Any, ...]:
    """Basic before Preferred before Extended, then stock by its order of
    magnitude, then price. Above 100,000 pieces more stock says nothing."""
    stock = stock_of(part)
    size = -1 if stock < quantity else min(5, int(math.log10(max(stock, 1))))
    price = price_at(part, quantity)
    return (size < 0, tier(part), -size, price if price is not None else 9e9, -stock, part["lcsc"])


def spec_of(part: Dict[str, Any]) -> Spec:
    return pv.read_row(
        part.get("description") or "", part.get("subcategory") or "", part.get("package") or ""
    )


def count_text(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:.1f}M"
    return f"{n / 1000:.0f}k" if n >= 10_000 else str(n)


def money(value: float) -> str:
    if value >= 1:
        return f"{value:.2f}"
    return f"{value:.4f}".rstrip("0").rstrip(".") if value else "0"


def maker(name: Any) -> str:
    words = str(name or "").replace("\xa0", " ").split()
    out = ""
    for word in words[:3]:
        if out and len(out) + len(word) > 17:
            break
        out = f"{out} {word}".strip()
    return out


def data_text(part: Dict[str, Any]) -> str:
    """The electrical data: value first for passives, else the catalogue's own words."""
    spec = spec_of(part)
    package = str(part.get("package") or "?")
    text = pv.describe(spec)
    if text and spec.kind == "Y":
        load = re.search(r"(?<![\w.])[\d.]+pF", part.get("description") or "")
        text += f" load {load[0]}" if load else ""
    if text:
        extra = {"tantalum": " tantalum", "electrolytic": " electrolytic"}.get(spec.style, "")
        return f"{text}{extra} {package}"
    description = pv.clean(part.get("description")).replace(" ROHS", "").strip(" -")
    if not description:
        return f"{package} (no data in the catalogue)"
    name = str(part.get("subcategory") or "")
    head = description
    if package in description:
        head, _, tail = description.rpartition(package)
        name = name or tail.strip()
    words = [w for w in head.split() if not re.match(r"^-?\d+℃", w)]
    head = " ".join(words)
    if len(head) > 60:
        head = head[:60].rsplit(" ", 1)[0] + " ..."
    if len(name) > 32:
        name = name[:32].rsplit(" ", 1)[0].rstrip(" ,-/")
    return " ".join(x for x in (name, head, package) if x)


def part_line(part: Dict[str, Any], quantity: int = 1, note: str = "") -> str:
    """``C25744 Basic 10kΩ ±1% 62.5mW 50V 0402 | 0402WGF1002TCE UNI ROYAL | stock 21.5M | 0.0033 USD``"""
    single = price_at(part, 1)
    price = f"{money(single)} USD" if single is not None else "no price"
    many = price_at(part, quantity)
    if quantity > 1 and many is not None and many != single:
        price += f", {money(many)} at {quantity}"
    stock = stock_of(part)
    text = (
        f"{part['lcsc']} {TIERS[tier(part)]} {data_text(part)} | "
        f"{part.get('mfr_part') or '?'} {maker(part.get('manufacturer'))}".rstrip()
        + f" | stock {count_text(stock)} | {price}"
    )
    if stock < quantity:
        text += " | NOT ENOUGH STOCK" if stock else " | OUT OF STOCK"
    return f"{text} | {note}" if note else text


# --------------------------------------------------------------------------- #
# Comparing
# --------------------------------------------------------------------------- #


def package_matches(have: str, want: str) -> bool:
    if have == want:
        return True
    return " " not in want and want.startswith(("QFN", "QFP", "LGA")) and have.split(" ")[0] == want


def misses(want: Spec, have: Spec, exact_dielectric: bool = False) -> Optional[frozenset]:
    """What *have* lacks of *want*; None when it is another part altogether."""
    if want.kind:
        kinds = {"R": ("R", "RN") if "x" in want.package else ("R",), "Y": ("Y", "X")}
        if have.kind not in kinds.get(want.kind, (want.kind,)):
            return None
    if want.style and have.style != want.style:
        return None
    if want.value is not None and not pv.same(want.value, have.value):
        return None
    if want.package and not package_matches(have.package, want.package):
        return None
    out = set()
    if want.dielectric and have.dielectric != want.dielectric:
        if exact_dielectric or not pv.dielectric_ok(have.dielectric, want.dielectric):
            out.add("dielectric")
    if want.tolerance is not None and (have.tolerance or 1e9) > want.tolerance * 1.0001:
        out.add("tolerance")
    for name in ("voltage", "current", "power"):
        wanted, there = getattr(want, name), getattr(have, name)
        if wanted is not None and (there or 0) < wanted * 0.9999:
            # A 0 ohm link has no meaningful power figure in some rows.
            out.add(name)
    if want.dcr is not None and (have.dcr or 1e9) > want.dcr * 1.0001:
        out.add("DCR")
    return frozenset(out)


def shortfall(missing: Sequence[str], want: Spec, have: Spec) -> str:
    """``! X5R, not X7R; 10V, below 16V``"""
    out = []
    for name in missing:
        if name == "dielectric":
            out.append(f"{have.dielectric or 'dielectric not given'}, not {want.dielectric}")
        elif name == "tolerance":
            got = f"±{have.tolerance:g}%" if have.tolerance else "tolerance not given"
            out.append(f"{got}, not ±{want.tolerance:g}%")
        else:
            unit = {"voltage": "V", "current": "A", "power": "W", "DCR": "Ω"}[name]
            field = "dcr" if name == "DCR" else name
            got_value, wanted = getattr(have, field), getattr(want, field)
            word = "above" if name == "DCR" else "below"
            got = pv.quantity(got_value, unit) if got_value else f"{name} not given"
            out.append(f"{got}, {word} {pv.quantity(wanted, unit)}")
    return "! " + "; ".join(out) if out else ""


def wanted_text(spec: Spec, package: str = "") -> str:
    out = []
    unit = pv.UNIT_OF_KIND.get(spec.kind, "")
    if spec.value is not None and unit:
        out.append(pv.quantity(spec.value, unit) + ("@100MHz" if spec.kind == "FB" else ""))
    elif spec.kind:
        out.append(
            {"R": "resistor", "C": "capacitor", "L": "inductor", "FB": "ferrite bead"}.get(
                spec.kind, "crystal" if spec.kind == "Y" else spec.kind
            )
        )
    out += spec.words
    if spec.package or package:
        out.append(package or re.sub(r"^XTAL-(\d+)-\d$", r"\1", spec.package))
    if spec.dielectric:
        out.append(spec.dielectric)
    for name, unit in (("voltage", "V"), ("current", "A"), ("power", "W")):
        value = getattr(spec, name)
        if value is not None:
            out.append("≥" + pv.quantity(value, unit))
    if spec.tolerance is not None:
        out.append(f"≤±{spec.tolerance:g}%")
    if spec.dcr is not None:
        out.append(f"DCR≤{pv.quantity(spec.dcr, 'Ω')}")
    return " ".join(out)


# --------------------------------------------------------------------------- #
# The catalogue
# --------------------------------------------------------------------------- #


def _phrase(text: str, prefix: bool = True) -> str:
    return '"' + text.replace('"', '""') + '"' + ("*" if prefix else "")


class PartSearch:
    """Searches over the connection of a ``JLCPCBPartsManager``."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    # -- rows ---------------------------------------------------------------- #

    def rows(
        self,
        match: str = "",
        where: Sequence[Tuple[str, Any]] = (),
        limit: int = MAX_ROWS,
    ) -> List[Dict[str, Any]]:
        conn = self.manager.conn
        if conn is None:
            return []
        sql, params = ["SELECT * FROM components WHERE 1=1"], []
        if match:
            sql.append(
                "AND rowid IN (SELECT rowid FROM components_fts WHERE components_fts MATCH ?)"
            )
            params.append(match)
        for clause, value in where:
            sql.append(f"AND {clause}")
            params += value if isinstance(value, (list, tuple)) else [value]
        sql.append(
            "ORDER BY CASE library_type WHEN 'Basic' THEN 0 WHEN 'Preferred' THEN 1 ELSE 2 END, "
            "stock DESC LIMIT ?"
        )
        params.append(limit)
        return [dict(row) for row in conn.execute(" ".join(sql), params)]

    def with_spec(
        self, want: Spec, where: Sequence[Tuple[str, Any]] = (), words: Sequence[str] = ()
    ) -> List[Dict[str, Any]]:
        """Rows that have the value of *want* in one of its spellings."""
        terms = []
        unit = pv.UNIT_OF_KIND.get(want.kind, "")
        if want.value is not None and unit:
            texts = [_phrase(t, prefix=False) for t in pv.spellings(want.value, unit)]
            terms.append("(" + " OR ".join(texts) + ")")
        elif want.kind in _KIND_TEXT:
            terms.append(_KIND_TEXT[want.kind])
        terms += [_phrase(w) for w in words]
        where = list(where)
        if want.package in pv.CHIP_METRIC:
            where.append(("package LIKE ?", f"{want.package}%"))
        if not terms and not where:
            return []
        return self.rows(" AND ".join(terms), where)

    def by_mpn(self, text: str, limit: int = 400) -> Tuple[List[Dict[str, Any]], str]:
        """Rows whose part number starts with, else contains, else begins like
        *text*. The second value is the text that was found."""
        text = text.strip().strip("*")
        if len(pv._squash(text)) < 3:
            return [], text
        found = self.rows("mfr_part : " + _phrase(text), limit=limit)
        if not found:
            escaped = re.sub(r"([\\%_])", r"\\\1", text)
            found = self.rows(where=[("mfr_part LIKE ? ESCAPE '\\'", f"%{escaped}%")], limit=limit)
        cut = text
        while not found and len(cut) > max(5, len(text) * 0.6):
            cut = cut[:-1].rstrip("-_./ ")
            found = self.rows("mfr_part : " + _phrase(cut), limit=limit)
        return found, cut

    # -- parametric ---------------------------------------------------------- #

    def matching(
        self, want: Spec, quantity: int = 1, exact_dielectric: bool = False
    ) -> List[Tuple[frozenset, Dict[str, Any]]]:
        """Every row with the kind, value and package of *want*, with what it
        lacks, best first among the equal."""
        out = []
        for part in self.with_spec(want):
            missing = misses(want, spec_of(part), exact_dielectric)
            if missing is not None:
                out.append((missing, part))
        out.sort(key=lambda item: rank(item[1], quantity))
        return out

    # -- search text --------------------------------------------------------- #

    def search(
        self,
        query: Optional[str] = None,
        category: Optional[str] = None,
        package: Optional[str] = None,
        library_type: Optional[str] = None,
        manufacturer: Optional[str] = None,
        in_stock: bool = True,
        limit: int = 8,
        quantity: int = 1,
    ) -> Dict[str, Any]:
        """Search by text and filters; ``text`` is the reply for the model."""
        limit, quantity = max(1, int(limit)), max(1, int(quantity))
        if not any((query, category, package, library_type, manufacturer)):
            return {
                "success": False,
                "message": 'give a query, for example {"query": "10k 0402 1%"}',
            }
        want = pv.read_text(query or "")
        where: List[Tuple[str, Any]] = []
        if category:
            like = f"%{category}%"
            where.append(
                (
                    "(category LIKE ? OR subcategory LIKE ? OR (category = '' AND description LIKE ?))",
                    [like, like, like],
                )
            )
        shown_package = package or ""
        if package:
            known = pv.package_of(package)
            if known:
                want.package = known
            else:
                where.append(("package LIKE ?", f"%{package}%"))
        if library_type and library_type != "All":
            where.append(("library_type = ?", library_type))
        if manufacturer:
            where.append(("manufacturer LIKE ?", f"%{manufacturer}%"))
        if in_stock:
            where.append(("stock > 0", []))

        notes: List[str] = []
        if len(want.words) == 1 and want.package in pv.CHIP_METRIC and want.value is None:
            m = re.match(r"^([1-9]\d)([0-7])$", want.words[0])
            if m:  # the three-digit code printed in part numbers: 106 is 10uF
                if want.kind == "R":
                    want.value = float(m[1]) * 10 ** int(m[2])
                else:
                    want.kind, want.value = "C", float(m[1]) * 10 ** (int(m[2]) - 12)
                notes.append(f"{want.words[0]} read as a value code")
                want.words = []
        if want.codes and not (want.words or want.value is not None):
            return self._codes(want.codes, quantity)
        rows, dropped_words = self._search_rows(want, where, notes)
        ranked = []
        for part in rows:
            missing = misses(want, spec_of(part), exact_dielectric=True)
            if missing is not None:
                ranked.append((missing, self._text_rank(want, part), part))
        ranked.sort(key=lambda item: self._order(item[1], rank(item[2], quantity)))

        asked = wanted_text(want, shown_package)
        chosen, gave_up = self._relax(ranked, want)
        found = [part for _, _, part in chosen]
        head = self._head(asked, found, gave_up, want, notes)
        lines = [head]
        for missing, _, part in chosen[:limit]:
            lines.append(
                part_line(part, quantity, shortfall(_ordered(missing), want, spec_of(part)))
            )
        if len(found) > limit:
            lines.append(f"{len(found) - limit} more, ranked lower: raise limit to see them")
        if found and all(tier(p) for p in found) and not gave_up:
            lines += self._basic_hint(ranked, want, quantity)
        if not found:
            lines += self._nothing(want, where, quantity)
        return {
            "success": True,
            "parts": found[:limit],
            "count": len(found[:limit]),
            "total": len(found),
            "relaxed": [*gave_up, *dropped_words],
            "text": "\n".join(lines),
        }

    def _codes(self, codes: Sequence[str], quantity: int) -> Dict[str, Any]:
        parts, lines = [], []
        for code in codes:
            part = self.manager.get_part_info(code)
            if part:
                parts.append(part)
                lines.append(part_line(part, quantity))
            else:
                lines.append(f"{code}: not in the local catalogue")
        head = f"{len(parts)} of {len(codes)} numbers found"
        return {
            "success": True,
            "parts": parts,
            "count": len(parts),
            "total": len(parts),
            "relaxed": [],
            "text": "\n".join([head, *lines]),
        }

    def _search_rows(
        self, want: Spec, where: List[Tuple[str, Any]], notes: List[str]
    ) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Candidate rows; gives up words one at a time when all together find nothing."""
        words = list(want.words)
        rows = self.with_spec(want, where, words)
        if rows or not words:
            return rows, []
        if len(words) == 1 and want.value is None and not want.kind:
            rows, cut = self.by_mpn(words[0])
            rows = self._filtered(rows, where)
            if rows and cut != words[0]:
                notes.append(f"no part number contains {words[0]}; shown: {cut}...")
            return rows, []
        kept, dropped = words[:], []
        # A word nothing has goes first, then ordinary words before part numbers.
        hopeless = [w for w in kept if not self.rows(_phrase(w), limit=1)]
        order = hopeless + [
            w for w in reversed(kept) if w not in hopeless and not re.search(r"\d", w)
        ]
        order += [w for w in reversed(kept) if w not in order]
        for word in order:
            if len(kept) == 1 and want.value is None:
                break  # only a kind or a package would be left
            kept.remove(word)
            dropped.append(word)
            rows = self.with_spec(want, where, kept)
            if rows:
                notes.append(f"nothing has {' '.join(repr(w) for w in dropped)}: left out")
                want.words = kept
                return rows, dropped
        return [], []

    def _filtered(self, rows: List[Dict[str, Any]], where: List[Tuple[str, Any]]) -> List[Any]:
        if not where or not rows:
            return rows
        codes = [r["lcsc"] for r in rows]
        marks = ",".join("?" * len(codes))
        return self.rows(where=[*where, (f"lcsc IN ({marks})", codes)])

    @staticmethod
    def _order(text: Tuple[int, int], base: Tuple[Any, ...]) -> Tuple[Any, ...]:
        """LM358DR2G (Basic) before a part called just LM358 (Extended); in one
        tier the exact number first."""
        by_number, texts = text
        return (by_number > 1, texts, base[0], base[1], by_number, *base[2:])

    @staticmethod
    def _text_rank(want: Spec, part: Dict[str, Any]) -> Tuple[int, int]:
        """An exact part number first; on chips the exact 3.3V before a mere maximum."""
        code = pv._squash(part.get("mfr_part") or "")
        words = [pv._squash(w) for w in want.words]
        by_number = 2
        if any(w and w == code for w in words):
            by_number = 0
        elif any(len(w) > 3 and re.search(r"\d", w) and code.startswith(w) for w in words):
            by_number = 1
        texts = 0
        if want.typed and not want.kind:
            have = set(pv.clean(part.get("description")).split())
            texts = sum(t not in have for t in want.typed)
        return by_number, texts

    @staticmethod
    def _relax(ranked: List[Any], want: Spec) -> Tuple[List[Any], List[str]]:
        """The rows that lack nothing, else those that lack least."""
        names = [n for n in RELAX if getattr(want, n) is not None and getattr(want, n) != ""]
        steps: List[List[str]] = [[]] + [[n] for n in names]
        steps += [names[:i] for i in range(2, len(names) + 1)]
        for step in steps:
            allowed = frozenset(step)
            chosen = [item for item in ranked if item[0] <= allowed]
            if chosen:
                if "voltage" in allowed:
                    # Downwards, but no further than needed: nearest rating first.
                    chosen.sort(key=lambda item: -(spec_of(item[2]).voltage or 0))
                return chosen, step
        return [], []

    @staticmethod
    def _head(
        asked: str, found: List[Dict[str, Any]], gave_up: List[str], want: Spec, notes: List[str]
    ) -> str:
        counts = [sum(tier(p) == i for p in found) for i in range(3)]
        split = ", ".join(f"{n} {name}" for n, name in zip(counts, TIERS) if n)
        extra = "".join(f" ({n})" for n in notes)
        fee_text = f" ({EXTENDED_FEE_USD:g} USD fee per number)" if counts[2] else ""
        if not found:
            return f"no part matches {asked}{extra}"
        if gave_up:
            said = {
                "dielectric": want.dielectric,
                "tolerance": f"±{want.tolerance:g}%" if want.tolerance else "",
                "power": f"≥{pv.quantity(want.power, 'W')}",
                "current": f"≥{pv.quantity(want.current, 'A')}",
                "voltage": f"≥{pv.quantity(want.voltage, 'V')}",
            }
            lost = ", ".join(f"{n} {said[n]}" for n in gave_up)
            return (
                f"NO part matches {asked}{extra}. Dropped: {lost}. "
                f"Without it {len(found)}: {split}{fee_text}"
            )
        return f"{len(found)} match {asked}{extra}: {split}{fee_text}"

    @staticmethod
    def _basic_hint(ranked: List[Any], want: Spec, quantity: int) -> List[str]:
        for missing, _, part in ranked:
            if missing and tier(part) == 0 and missing <= {"dielectric", "tolerance", "voltage"}:
                note = shortfall(_ordered(missing), want, spec_of(part))
                return ["Basic, if this is acceptable:", part_line(part, quantity, note)]
        return []

    def _nothing(self, want: Spec, where: List[Tuple[str, Any]], quantity: int) -> List[str]:
        if want.value is None:
            return ["Try fewer words, or the part number alone."]
        if want.package:
            rows = self.with_spec(replace(want, package=""), where)
            other = [
                p for p in rows if misses(replace(want, package=""), spec_of(p)) == frozenset()
            ]
            other.sort(key=lambda p: rank(p, quantity))
            seen: Dict[str, Dict[str, Any]] = {}
            for part in other:
                seen.setdefault(part["package"], part)
            if seen:
                lines = [f"In other packages ({len(seen)}):"]
                return lines + [part_line(p, quantity) for p in list(seen.values())[:3]]
        return ["No such value in the catalogue; find_standard_values lists the nearest ones."]

    # -- alternatives -------------------------------------------------------- #

    def alternatives(self, code: str, limit: int = 5, quantity: int = 1) -> Dict[str, Any]:
        """Parts that can stand in for *code*: same kind, value and package,
        ratings at least as good."""
        part = self.manager.get_part_info(code)
        if not part:
            return {"success": False, "message": f"{code} is not in the local catalogue"}
        have = spec_of(part)
        note = ""
        if have.kind in pv.UNIT_OF_KIND and have.value is not None:
            want = replace(have, currents=(), codes=[], words=[], typed=[])
            if have.kind == "R":
                want.current = None
            if have.kind in ("C", "Y"):
                want.current = want.power = want.dcr = None
                if have.kind == "Y":
                    want.voltage = None
            if have.kind in ("L", "FB"):
                want.voltage = want.power = None
            if want.package:
                found = [p for missing, p in self.matching(want, quantity) if not missing]
            else:
                found = [
                    p
                    for missing, p in self.matching(want, quantity)
                    if not missing and p["package"] == part["package"]
                ]
            what = "same value and package, ratings at least as good"
        elif have.kind == "D" and have.voltage and have.current and part.get("subcategory"):
            found = []
            for p in self.rows(where=[("subcategory = ?", part["subcategory"])]):
                other = spec_of(p)
                if (
                    pv.package_of(p["package"]) == have.package
                    and (other.voltage or 0) >= have.voltage
                    and (other.current or 0) >= have.current
                ):
                    found.append(p)
            found.sort(key=lambda p: rank(p, quantity))
            what = (
                f"{part['subcategory']} in the same package, voltage and current at least as high"
            )
            note = "Compare forward voltage and leakage in the datasheets."
        else:
            found, what = (
                self._same_number(part, quantity),
                "same part number apart from its ending",
            )
            note = "Chips with other part numbers are not compared; pinout and ending: datasheet."
        if have.kind in ("L", "FB") and len(have.currents) > 1:
            # Two currents, rated and saturation, in no stated order: both must hold.
            found = [p for p in found if max(spec_of(p).currents or (0,)) >= have.currents[-1]]
        found = [p for p in found if p["lcsc"] != code and stock_of(p) > 0]
        price = price_at(part, quantity)
        lines = [f"{len(found)} alternatives ({what}) for:", part_line(part, quantity)]
        if not found:
            lines[0] = f"no alternative ({what}) for:"
        for p in found[:limit]:
            other_price = price_at(p, quantity)
            saving = []
            if fee(part) and not fee(p):
                saving.append(f"saves the {EXTENDED_FEE_USD:g} USD fee")
            if price and other_price is not None and other_price < price * 0.995:
                saving.append(f"{100 * (1 - other_price / price):.0f}% cheaper")
            lines.append(part_line(p, quantity, ", ".join(saving)))
        if len(found) > limit:
            lines.append(f"{len(found) - limit} more, ranked lower: raise limit to see them")
        if note:
            lines.append(note)
        return {
            "success": True,
            "alternatives": found[:limit],
            "total": len(found),
            "reference_price": price_at(part, 1),
            "text": "\n".join(lines),
        }

    def _same_number(self, part: Dict[str, Any], quantity: int) -> List[Dict[str, Any]]:
        code = str(part.get("mfr_part") or "")
        stem = code[: max(5, len(code) - 2)].rstrip("-_./ ")
        rows, _ = self.by_mpn(stem)
        want = pv.package_of(part.get("package") or "")
        out = [
            p
            for p in rows
            if str(p.get("mfr_part") or "").upper().startswith(stem.upper())
            and len(p["mfr_part"]) <= len(code) + 3
            and (pv.package_of(p["package"]) == want if want else p["package"] == part["package"])
        ]
        out.sort(key=lambda p: rank(p, quantity))
        return out

    def improvements(self, part: Dict[str, Any], quantity: int = 1) -> Optional[Dict[str, Any]]:
        """The best Basic or Preferred part with the same or better data, or None."""
        have = spec_of(part)
        if tier(part) < 2 or have.kind not in pv.UNIT_OF_KIND or have.value is None:
            return None
        result = self.alternatives(part["lcsc"], limit=1, quantity=quantity)
        best = (result.get("alternatives") or [None])[0]
        return best if best and tier(best) < 2 and stock_of(best) >= quantity else None


def _ordered(missing: frozenset) -> List[str]:
    return sorted(missing, key=lambda n: RELAX.index(n) if n in RELAX else 9)
