"""wire_nets, unwire_nets, check_nets: connect schematic pins by name, not by coordinates.

The caller says which pins belong together. The planner draws the wires
(``schematic_wiring_plan``), and KiCad's own netlist decides whether the result is
right: every change is first tried on a copy of the project, then written, then
checked again. A sheet that fails the last check gets its old bytes back.
"""

import logging
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Set, Tuple

import sexpdata
from commands.dynamic_symbol_loader import DynamicSymbolLoader
from commands.schematic_batch import SchematicBatchCommands
from commands.schematic_legibility import (
    at_of,
    collect,
    display_text,
    find,
    first,
    lib_bbox,
)
from commands.schematic_router import IU, STEP
from commands.schematic_text_metrics import text_height, text_width
from commands.schematic_wiring_model import (
    Drawing,
    Key,
    Pin,
    Point,
    Project,
    RequestError,
    Shadow,
    at_text,
    cut_items,
    inside,
    kicad_netlist,
    match_pins,
    mm,
    nets_of,
    pin_list,
    split_pin,
)
from commands.schematic_wiring_plan import Cluster, Job, Planner, Shape, rect_of
from commands.wire_manager import WireManager, _find_insertion_point
from utils.file_io import read_text_preserve_newline, write_text_atomic
from utils.kicad_netlist import Netlist
from utils.power_reference import resolve_placement_reference
from utils.sexpr_format import prettify

logger = logging.getLogger("kicad_interface")

STYLES = ("auto", "wire", "label", "power")
Nets = Dict[str, Set[Key]]


class NotVerified(RuntimeError):
    """KiCad gave no netlist, so nothing can be proved."""


# -- shared pieces -------------------------------------------------------------


def _automatic(name: str) -> bool:
    return name.startswith(("Net-(", "unconnected-("))


def _short(name: str) -> str:
    return display_text(name.rsplit("/", 1)[-1])


def _words(keys: Any) -> str:
    return " ".join(f"{ref}.{pin}" for ref, pin in sorted(keys, key=_natural))


def _natural(key: Key) -> Tuple[Any, ...]:
    def parts(text: str) -> Tuple[Any, ...]:
        head = text.rstrip("0123456789")
        return head, int(text[len(head) :] or 0)

    return (*parts(key[0]), *parts(key[1]))


def _sheet_path(params: Dict[str, Any]) -> Path:
    path = Path(str(params.get("schematicPath") or ""))
    if path.suffix != ".kicad_sch" or not path.is_file():
        raise RequestError(f'schematicPath: "{path}" is not an existing .kicad_sch file')
    return path


def _netlist(top: Path) -> Netlist:
    try:
        return kicad_netlist(top)
    except RuntimeError as exc:
        raise NotVerified(str(exc)) from exc


def _reply(run: Callable[[], Tuple[bool, str]]) -> Dict[str, Any]:
    try:
        ok, text = run()
        return {"success": ok, "message": text}
    except RequestError as exc:
        return {"success": False, "message": str(exc)}
    except NotVerified as exc:
        return {
            "success": False,
            "message": f"not verified: {exc}\nThe schematic was not changed.",
        }


class Sheet:
    """One sheet with its project and KiCad's view of it."""

    def __init__(self, path: Path):
        self.path = path
        self.bytes = path.read_bytes()
        self.text, self.newline = read_text_preserve_newline(path)
        self.project = Project(path)
        self.drawing = Drawing(self.text, self.project.paths, self.project.name)
        self.netlist = _netlist(self.project.top)
        self.nets: Nets = nets_of(self.netlist)
        drawing = self.drawing
        self.pins_at: Dict[Any, List[Pin]] = defaultdict(list)
        self.wires_at: Dict[Any, List[int]] = defaultdict(list)
        self.names_at: Dict[Any, Set[str]] = defaultdict(set)
        self.net_at: Dict[Any, str] = {}
        for pin in drawing.all_pins():
            group = drawing.group_of(pin.at)
            self.pins_at[group].append(pin)
            for key in drawing.keys(pin)[:1]:
                if key in self.netlist.pad_nets:
                    self.net_at[group] = self.netlist.pad_nets[key]
            if pin.symbol >= 0:
                symbol = drawing.symbols[pin.symbol]
                if symbol.power and pin.type == "power_in":
                    self.names_at[group].add(symbol.value)
        for index in range(len(drawing.wires)):
            self.wires_at[drawing.group_of_wire(index)].append(index)
        for label in drawing.labels:
            if label.kind != "directive_label":
                self.names_at[drawing.group_of(label.at)].add(display_text(label.name))

    def net_names(self, net: str) -> Set[str]:
        """Every name the net carries on this sheet, and KiCad's own unless automatic."""
        found = {n for g, other in self.net_at.items() if other == net for n in self.names_at[g]}
        if not _automatic(net):
            found.add(_short(net))
        return found

    def groups_named(self, name: str) -> List[Any]:
        return [g for g, names in self.names_at.items() if name in names]

    def pieces(self, groups: Set[Any]) -> Set[Any]:
        """*groups* and every other piece of the drawing on the same nets or names."""
        nets = {self.net_at[g] for g in groups if g in self.net_at}
        names = {n for g in groups for n in self.names_at.get(g, ())}
        more = {g for g, net in self.net_at.items() if net in nets}
        return groups | more | {g for n in names for g in self.groups_named(n)}


def _resolve(drawing: Drawing, text: Any, netlist: Netlist) -> List[Pin]:
    """The pins on this sheet that *text* means."""
    ref, wanted = split_pin(text)
    owners: List[Any] = [s for s in drawing.symbols if ref == s.reference or ref in s.references]
    owners = owners or [s for s in drawing.symbols if ref.upper() == s.reference.upper()]
    blocks = [] if owners else [b for b in drawing.sheets if b.name == ref]
    pins = [p for owner in owners or blocks for p in owner.pins]
    if owners or blocks:
        hits = match_pins(wanted, pins)
        if hits:
            return hits
        elsewhere = [p for r, p in netlist.pad_nets if r == ref]
        if wanted in elsewhere:
            raise RequestError(f"{ref}.{wanted}: that unit of {ref} is on another sheet")
        raise RequestError(f'{ref} has no pin "{wanted}". Its pins: {pin_list(pins)}')
    for part in netlist.components:
        if part["reference"] == ref:
            raise RequestError(
                f"{ref} is on sheet {part['sheetfile']}, not on this one. "
                "Give both ends the same net name in one call per sheet"
            )
    known = sorted({s.reference for s in drawing.symbols if not s.reference.startswith("#")})
    sheets = [b.name for b in drawing.sheets]
    raise RequestError(
        f'no part "{ref}" on this sheet. Parts here: {", ".join(known) or "none"}'
        + (f"; sheet blocks: {', '.join(sheets)}" if sheets else "")
    )


# -- proof ---------------------------------------------------------------------


class Wanted(NamedTuple):
    """What the netlist must say about one net after the change."""

    pins: List[Set[Key]]  # one set per use of the sheet
    open_ended: bool  # it leaves the sheet through a hierarchical label or sheet pin


def _expected(before: Nets, wanted: List[Wanted]) -> List[Set[Key]]:
    """The nets as they must be: those of before, joined where the request says so."""
    groups = [set(keys) for keys in before.values()]
    for want in wanted:
        for keys in want.pins:
            hit = [g for g in groups if g & keys]
            if len(hit) > 1:
                groups = [g for g in groups if not g & keys] + [set().union(*hit)]
    return groups


def _differences(
    before: Nets, after: Nets, wanted: List[Wanted]
) -> Tuple[Dict[int, str], List[str], Dict[int, Set[Key]]]:
    """(what is wrong with each wanted net, what else changed, pins joined off-sheet)."""
    wrong: Dict[int, str] = {}
    extra: Dict[int, Set[Key]] = {}
    net_of = {key: name for name, keys in after.items() for key in keys}
    accounted: Set[Key] = set()
    groups = _expected(before, wanted)
    for index, want in enumerate(wanted):
        for keys in want.pins:
            if not keys:
                continue
            goal = next((g for g in groups if g & keys), keys)
            names = {net_of.get(key, "no net") for key in keys}
            if len(names) > 1:
                wrong[index] = "KiCad still sees separate nets: " + "; ".join(
                    f"{n}: {_words(k for k in keys if net_of.get(k, 'no net') == n)}"
                    for n in sorted(names)
                )
                continue
            actual = after.get(names.pop(), set())
            surplus = actual - goal
            if (
                surplus
                and want.open_ended
                and all(keys_ <= actual for keys_ in before.values() if keys_ & surplus)
            ):
                extra.setdefault(index, set()).update(surplus)
            elif surplus:
                wrong[index] = f"it would also join {_words(surplus)}"
            elif goal - actual:
                wrong[index] = f"it would cut off {_words(goal - actual)}"
            accounted |= actual | goal
    others = []
    for name, keys in before.items():
        if keys & accounted:
            continue
        now = {net_of.get(key, "no net") for key in keys}
        if now != {name} or after.get(name) != keys:
            others.append(f"net {name} would change ({_words(keys)})")
    return wrong, others, extra


# -- wire_nets -------------------------------------------------------------------


class Request:
    def __init__(self, number: int, name: str, style: str):
        self.number = number
        self.name = name
        self.style = style
        self.pins: List[Pin] = []
        self.groups: Set[Any] = set()
        self.job: Optional[Job] = None
        self.refused = ""
        self.keep_name = False  # the net keeps the name it has
        self.joined: List[str] = []  # pins that were on it already
        self.wanted = Wanted([], False)
        self.marks: Set[int] = set()  # no-connect marks to take off

    def title(self, drawing: Drawing) -> str:
        return self.name or f"{drawing.title(self.pins[0])} net"


def _power_shape(loader: Any, name: str) -> Optional[Shape]:
    """The stock symbol ``power:<name>``, if there is one."""
    try:
        block = loader.extract_symbol_from_library("power", name)
    except Exception:  # an unreadable library is a missing one
        block = None
    if not block:
        return None
    definition = sexpdata.loads(block)
    box = lib_bbox(definition, 1)
    pins = [p for part in find(definition, "symbol") for p in find(part, "pin")]
    if box is None or len(pins) != 1 or at_of(pins[0])[:2] != (0.0, 0.0):
        return None
    body = rect_of((box[0], -box[3], box[2], -box[1]))
    x = y = 0.0
    for field in find(definition, "property"):
        if str(field[1]) == "Value":
            x, y, _ = at_of(field)
    w, h = text_width(name, 1.27) / 2, text_height(1.27) / 2
    text = rect_of((x - w, -y - h, x + w, -y + h))
    return Shape(f"power:{name}", name, -box[1] > box[3], body, text)


class WireNets:
    """One call of wire_nets."""

    def __init__(self, sheet: Sheet, nets: List[Dict[str, Any]]):
        self.sheet = sheet
        self.loader = DynamicSymbolLoader(project_path=sheet.path.parent)
        self.requests = self._read(nets)
        for request in self.requests:
            self._judge(request)

    # -- the request -----------------------------------------------------------

    def _read(self, nets: Any) -> List[Request]:
        if not isinstance(nets, list) or not nets:
            raise RequestError('nets: give a list, for example [{"pins": ["J1.1", "U2.VIN"]}]')
        drawing = self.sheet.drawing
        found: List[Request] = []
        errors: List[str] = []
        owner: Dict[Tuple[int, str, Point], Request] = {}
        for number, net in enumerate(nets, 1):
            given = net.get("pins") if isinstance(net, dict) else None
            if not isinstance(given, list) or not given:
                errors.append(f"net {number}: pins is missing")
                continue
            name = display_text(str(net.get("name") or "").strip())
            style = str(net.get("style") or "auto")
            if style not in STYLES:
                errors.append(f'net {number}: style "{style}"; valid: {", ".join(STYLES)}')
                continue
            request = next((r for r in found if name and r.name == name), None)
            if request is None:
                request = Request(number, name, style)
                found.append(request)
            for text in given:
                try:
                    pins = _resolve(drawing, text, self.sheet.netlist)
                except RequestError as exc:
                    errors.append(f"net {number}: {exc}")
                    continue
                for pin in pins:
                    key = (pin.symbol, pin.number, pin.at)
                    other = owner.setdefault(key, request)
                    if other is not request:
                        errors.append(
                            f"net {number}: {drawing.title(pin)} is also in net {other.number}; "
                            "list all pins of a net together"
                        )
                    elif pin not in request.pins:
                        request.pins.append(pin)
            if request.pins and len(request.pins) < 2 and not name:
                errors.append(f"net {number}: one pin and no name; add a pin or a name")
            if style == "power" and not _power_shape(self.loader, name):
                errors.append(
                    f'net {number}: style "power" needs a name with a stock symbol, '
                    f'and there is no power:{name or "?"}; use "auto"'
                )
        if errors:
            raise RequestError(
                "Nothing was wired, the request has errors:\n" + "\n".join(dict.fromkeys(errors))
            )
        return found

    def _judge(self, request: Request) -> None:
        """Refuse what would merge nets nobody asked to merge; else make the job."""
        sheet, drawing = self.sheet, self.sheet.drawing
        request.groups = {drawing.group_of(p.at) for p in request.pins}
        asked = {key for p in request.pins for key in drawing.keys(p)[:1]}
        touched = sorted({sheet.net_at[g] for g in request.groups if g in sheet.net_at})
        real = {net: sheet.net_names(net) for net in touched if sheet.net_names(net)}
        loose = {n for g in request.groups if g not in sheet.net_at for n in sheet.names_at[g]}
        name = request.name
        if not name:
            names = sorted({_short(net) for net in real} | loose)
            if len(names) > 1:
                parts = [f"{net} has {_words(sheet.nets[net])}" for net in real]
                request.refused = f"it would join nets with different names: {', '.join(names)}" + (
                    f" ({'; '.join(parts)})" if parts else ""
                )
                return
            if names:
                name = names[0]
                request.keep_name = True
        else:
            for net, names in real.items():
                if name not in names:
                    request.refused = (
                        f"net {net} is there already with {_words(sheet.nets[net])}; "
                        f'joining it to "{name}" would merge two named nets. '
                        f"unwire_nets takes a wrong connection off"
                    )
                    return
            if loose - {name}:
                request.refused = f"it is labelled {', '.join(sorted(loose))} already"
                return
        for net in touched:
            others = sheet.nets[net] - asked
            if others and not (request.name and net in real):
                have = f"{net} also has {_words(others)}, which the request does not list"
                if net in real:
                    fix = f'pass name "{_short(net)}" to join it'
                else:
                    fix = f"list them too: {_words(asked | sheet.nets[net])}"
                request.refused = f"{have}; {fix}"
                return
        self._make_job(request, name)

    def _make_job(self, request: Request, name: str) -> None:
        sheet, drawing = self.sheet, self.sheet.drawing
        power_name = bool(name) and SchematicBatchCommands._is_power_net_name(name)
        shape = None
        if name and (power_name or request.style == "power"):
            shape = _power_shape(self.loader, name)
        kind = "signal"
        if shape is not None:
            kind = "ground" if shape.down else "supply"
        elif power_name and "GND" not in name.upper():
            kind = "supply"
        job = Job(name, request.style, kind, shape)
        named = set(sheet.groups_named(name)) if name else set()
        pieces = sheet.pieces(request.groups | named)
        on_net = named | {
            g for g in pieces if name and name in sheet.net_names(sheet.net_at.get(g, "Net-("))
        }
        left = set(pieces)

        def cluster(groups: Set[Any], on: bool) -> Cluster:
            return Cluster(
                [p for g in groups for p in sheet.pins_at.get(g, [])],
                [w for g in groups for w in sheet.wires_at.get(g, [])],
                on,
            )

        # A power symbol that stands alone waits for its wire.
        for group in sorted(on_net, key=str):
            pins = sheet.pins_at.get(group, [])
            alone = pins and not sheet.wires_at.get(group) and group not in sheet.net_at
            if alone and all(p.symbol >= 0 and drawing.symbols[p.symbol].power for p in pins):
                spare = cluster({group}, True)
                spare.spare = True
                job.clusters.append(spare)
                left.discard(group)
        together = on_net & left
        if together:
            job.clusters.append(cluster(together, True))
        left -= together
        while left:
            group = min(left, key=str)
            net = sheet.net_at.get(group)
            same = {g for g in left if g == group or net and sheet.net_at.get(g) == net}
            job.clusters.append(cluster(same, False))
            left -= same
        job.clusters = [c for c in job.clusters if c.pins or c.wires]
        job.clusters.sort(key=lambda c: min(p.at for p in c.pins) if c.pins else (0, 0))
        job.needs_name = bool(name) and not on_net
        request.job = job
        request.joined = [
            drawing.title(p)
            for p in request.pins
            if any(
                p in c.pins
                and (c.on_net and not c.spare or len(set(c.pins) & set(request.pins)) > 1)
                for c in job.clusters
            )
        ]
        # What the netlist must say afterwards, for every use of the sheet.
        uses: List[Set[Key]] = []
        for use in range(len(drawing.paths)):
            keys: Set[Key] = set()
            for c in job.clusters:
                for p in c.pins:
                    keys.update(drawing.keys(p)[use : use + 1])
            uses.append(keys)
        everywhere = name in sheet.nets
        if shape is not None or everywhere:
            uses = [set().union(*uses)]
            if uses[0]:
                uses[0] |= sheet.nets.get(name, set())
        labels = {drawing.group_of(label.at) for label in drawing.labels if label.kind != "label"}
        leaves = any(p.symbol < 0 for c in job.clusters for p in c.pins)
        request.wanted = Wanted(uses, leaves or bool(labels & pieces))
        for p in request.pins:
            mark = drawing.no_connects.get(p.at)
            if mark is not None:
                request.marks.add(mark)

    # -- drawing -----------------------------------------------------------------

    def plan(self) -> Planner:
        jobs = [r.job for r in self.requests if r.job is not None and not r.refused]
        for job in jobs:
            job.problem, job.notes = "", []
        planner = Planner(self.sheet.drawing, collect(self.sheet.path), jobs)
        planner.run()
        for request in self.requests:
            if request.job is not None and request.job.problem and not request.refused:
                request.refused = request.job.problem
        return planner

    def draw(self, planner: Planner, shadow: Shadow) -> str:
        """Write the plan into the shadow copy; returns its text."""
        text = self.sheet.text
        jobs = [r for r in self.requests if r.job is not None and not r.refused]
        text = cut_items(text, {m for r in jobs for m in r.marks})
        write_text_atomic(shadow.sheet, text, self.sheet.newline)
        for request in jobs:
            job = request.job
            assert job is not None
            for node in job.state.symbols:
                assert job.shape is not None
                library, symbol = job.shape.lib_id.split(":", 1)
                reference, error = resolve_placement_reference(
                    self.loader, shadow.sheet, library, symbol, None
                )
                if error or reference is None:
                    raise RequestError(error or "no reference for a power symbol")
                x, y = planner.grid.point(node)
                self.loader.add_component(
                    shadow.sheet, library, symbol, reference, job.shape.value, "", x / IU, y / IU
                )
        text, _ = read_text_preserve_newline(shadow.sheet)
        items: List[list] = []
        for request in jobs:
            job = request.job
            assert job is not None
            for a, b in planner.wires_of(job):
                items.append(WireManager._make_wire_sexp(_place(a), _place(b)))
            for p in planner.junctions_of(job):
                items.append(WireManager._make_junction_sexp(*_place(p)))
            for node, direction in job.state.labels:
                at = _place(planner.grid.point(node))
                items.append(WireManager._make_label_sexp(job.name, at, "label", 90 * direction))
        text = _insert(text, items)
        write_text_atomic(shadow.sheet, text, self.sheet.newline)
        return text

    def faults(self, after: Netlist, text: str) -> Tuple[Dict[int, str], List[str]]:
        """What KiCad's netlist and the drawing say against each request."""
        live = [r for r in self.requests if r.job is not None and not r.refused]
        wrong, others, extra = _differences(
            self.sheet.nets, nets_of(after), [r.wanted for r in live]
        )
        found = {live[i].number: why for i, why in wrong.items()}
        for i, keys in extra.items():
            note = f"through the sheet's own pins it also reaches {_words(keys)}"
            job = live[i].job
            if job is not None and note not in job.notes:
                job.notes.append(note)
        # Power symbols and sheet pins are not in the netlist: follow the drawing.
        drawing = Drawing(text, self.sheet.project.paths, self.sheet.project.name)
        named: Dict[Any, Set[str]] = defaultdict(set)
        for label in drawing.labels:
            named[drawing.group_of(label.at)].add(display_text(label.name))
        for symbol in drawing.symbols:
            if symbol.power:
                for p in symbol.pins:
                    if p.type == "power_in":
                        named[drawing.group_of(p.at)].add(symbol.value)
        for request in live:
            name = request.job.name if request.job else ""
            groups = {drawing.group_of(p.at) for p in request.pins}
            apart = {g for g in groups if not name or name not in named[g]}
            if len(groups) > 1 and apart and request.number not in found:
                pins = [drawing.title(p) for p in request.pins if drawing.group_of(p.at) in apart]
                found[request.number] = f"the drawing does not reach {' '.join(pins)}"
        return found, others

    # -- the call ------------------------------------------------------------------

    def run(self, dry_run: bool) -> Tuple[bool, str]:
        text = ""
        planner = None
        with Shadow(self.sheet.project) as shadow:
            for _attempt in range(len(self.requests) + 1):
                if not self._live():
                    break
                planner = self.plan()
                if not self._live():
                    break
                text = self.draw(planner, shadow)
                if not self._changes(planner):
                    break
                wrong, others = self.faults(_netlist(shadow.top), text)
                if not wrong and not others:
                    break
                blamed = [r for r in self._live() if r.number in wrong] or self._live()
                for request in blamed:
                    request.refused = wrong.get(request.number) or "; ".join(others)
        live = self._live()
        changes = bool(planner is not None and live and self._changes(planner))
        if changes and not dry_run:
            failure = self._write(text)
            if failure:
                return False, failure
        return bool(live), self._report(planner, dry_run, changes)

    def _live(self) -> List[Request]:
        return [r for r in self.requests if not r.refused]

    def _changes(self, planner: Planner) -> bool:
        for request in self._live():
            job = request.job
            if job is not None and (
                job.state.edges
                or job.state.symbols
                or job.state.labels
                or request.marks
                or planner.junctions_of(job)
            ):
                return True
        return False

    def _write(self, text: str) -> str:
        """Write the sheet and prove it; '' when KiCad agrees, else what went wrong."""
        path = self.sheet.path
        if path.read_bytes() != self.sheet.bytes:
            return f"{path.name} was changed by someone else meanwhile; nothing was written"
        try:
            write_text_atomic(path, text, self.sheet.newline)
            wrong, others = self.faults(_netlist(self.sheet.project.top), text)
        except BaseException as exc:
            _restore(path, self.sheet.bytes)
            if not isinstance(exc, Exception):
                raise
            return f"not verified: {exc}\n{path.name} was restored, nothing is wired."
        if not wrong and not others:
            return ""
        _restore(path, self.sheet.bytes)
        lines = [f"KiCad's netlist is not as asked; {path.name} was restored, nothing is wired."]
        for request in self._live():
            if request.number in wrong:
                lines.append(f"{request.title(self.sheet.drawing)}: {wrong[request.number]}")
        return "\n".join(lines + others)

    def _report(self, planner: Optional[Planner], dry_run: bool, changes: bool) -> str:
        drawing = self.sheet.drawing
        live, name = self._live(), self.sheet.path.name
        refused = [r for r in self.requests if r.refused]
        done = f"{len(live)} of {len(self.requests)}" if refused else str(len(live))
        plural = "net" if len(self.requests) == 1 else "nets"
        if not live:
            head = f"Wired nothing on {name}: {len(refused)} {plural} refused"
        elif not changes:
            head = f"All of it is connected already on {name}: {done} {plural}; nothing changed"
        elif dry_run:
            head = (
                f"dryRun: {done} {plural} can be wired on {name}, "
                "checked on a copy against KiCad's netlist: OK. Nothing was written"
            )
        else:
            head = f"Wired {done} {plural} on {name}, checked against KiCad's netlist: OK"
        lines = [head]
        warnings: List[str] = []
        for request in live:
            assert planner is not None and request.job is not None
            pins = " ".join(drawing.title(p) for p in request.pins)
            lines.append(f"{request.job.name or 'unnamed'}: {pins} | {self._how(planner, request)}")
            off = [
                f"{drawing.title(p)} {at_text(p.at)}"
                for p in request.pins
                if p.at[0] % STEP or p.at[1] % STEP
            ]
            if off:
                warnings.append(f"off the 1.27 mm grid, wired where they are: {', '.join(off)}")
        lines += [f"REFUSED {r.title(drawing)}: {r.refused}" for r in refused]
        if changes:
            warnings += self._leftovers(planner)
        return "\n".join(lines + [f"Note: {w}" for w in dict.fromkeys(warnings)])

    def _how(self, planner: Planner, request: Request) -> str:
        """What was drawn for one net, in a few words."""
        job = request.job
        assert job is not None
        wires, state = planner.wires_of(job), job.state
        words = []
        if not wires and not state.symbols and not state.labels:
            words.append("already connected" if not request.marks else "connected")
            if job.name and request.keep_name:
                words.append(f"it is net {job.name}")
        else:
            level = [(abs(b[0] - a[0]), a[1]) for a, b in wires if a[1] == b[1]]
            symbols = Counter(planner.grid.point(n)[1] for n in state.symbols)
            if state.apart:
                stubs = len(state.labels)
                asked = job.style == "label"
                words.append(f"{stubs} label{'s' * (stubs != 1)} \"{job.name}\"")
                if not asked:
                    words.append("no clean way for a wire")
            elif job.kind == "supply" and len(job.clusters) > 1 and level:
                rows: Dict[int, int] = defaultdict(int)
                for length, y in level:
                    rows[y] += length
                words.append(f"rail y={mm(max(rows, key=lambda y: (rows[y], -y)))}")
            elif job.kind == "ground" and state.symbols:
                pass
            elif wires:
                bends = _bends(wires)
                words.append(
                    "straight wire" if not bends else f"wire, {bends} bend{'s' * (bends != 1)}"
                )
            if state.symbols and job.shape is not None:
                count = len(state.symbols)
                rows_text = ", ".join(mm(y) for y in sorted(symbols))
                words.append(
                    f"{job.shape.value} symbol"
                    if count == 1
                    else f"{count} {job.shape.value} symbols"
                )
                if job.kind == "ground":
                    words.append(f"y={rows_text}")
            elif job.kind == "ground":
                words.append(f"to the {job.name} symbols there")
            if state.labels and not state.apart:
                words.append("label")
            if state.crossings:
                words.append(f"crosses {state.crossings} wire{'s' * (state.crossings != 1)}")
            if request.joined:
                words.append(f"on it already: {' '.join(request.joined)}")
        if request.marks:
            words.append("no-connect mark removed")
        return ", ".join(words + job.notes)

    def _leftovers(self, planner: Optional[Planner]) -> List[str]:
        """Power symbols and flags that stand on the sheet without a connection."""
        sheet, drawing = self.sheet, self.sheet.drawing
        asked = {p for r in self._live() for p in r.pins}
        ends: Set[Point] = set()
        for request in self._live():
            if planner is not None and request.job is not None:
                ends |= {p for wire in planner.wires_of(request.job) for p in wire}
        open_: List[str] = []
        flags: List[str] = []
        for symbol in drawing.symbols:
            for pin in symbol.pins if symbol.power else ():
                group = drawing.group_of(pin.at)
                if pin in asked or pin.at in ends or len(sheet.pins_at[group]) > 1:
                    continue
                if sheet.wires_at.get(group):
                    continue
                (flags if pin.type == "power_out" else open_).append(
                    f"{symbol.reference} {symbol.value}"
                )
        found = []
        if flags:
            ref = flags[0].split()[0]
            found.append(
                f"not connected: {', '.join(flags)}; add \"{ref}.1\" to the pins of its net"
            )
        if open_:
            found.append(f"power symbols without a connection: {', '.join(open_)}")
        return found


def _place(p: Point) -> List[float]:
    return [_plain(p[0]), _plain(p[1])]


def _plain(value: int) -> Any:
    v = round(value / IU, 4)
    return int(v) if v == int(v) else v


def _bends(wires: List[Tuple[Point, Point]]) -> int:
    ends: Dict[Point, List[int]] = defaultdict(list)
    for a, b in wires:
        for p in (a, b):
            ends[p].append(0 if a[1] == b[1] else 1)
    return sum(1 for axes in ends.values() if len(axes) == 2 and axes[0] != axes[1])


def _insert(text: str, items: List[list]) -> str:
    """*text* with new top-level items, every other byte as it was."""
    if not items:
        return text
    block = "".join(
        "\t" + line + "\n"
        for item in items
        for line in prettify(sexpdata.dumps(item)).rstrip("\n").split("\n")
    )
    at = _find_insertion_point(text)
    line = text.rfind("\n", 0, at) + 1
    if text[line:at].strip():
        text = text[:at] + "\n" + block + text[at:]
    else:
        text = text[:line] + block + text[line:]
    sexpdata.loads(text)
    return text


def _restore(path: Path, content: bytes) -> None:
    temporary = path.with_name(path.name + ".mcp-tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


def wire_nets(params: Dict[str, Any]) -> Dict[str, Any]:
    def run() -> Tuple[bool, str]:
        sheet = Sheet(_sheet_path(params))
        return WireNets(sheet, params.get("nets") or []).run(bool(params.get("dryRun", False)))

    return _reply(run)


# -- check_nets --------------------------------------------------------------------


def check_nets(params: Dict[str, Any]) -> Dict[str, Any]:
    def run() -> Tuple[bool, str]:
        path = _sheet_path(params)
        netlist = _netlist(Project(path).top)
        expected = params.get("expected")
        if not expected:
            return True, _netlist_text(netlist)
        return True, _compare(netlist, expected, bool(params.get("strict", False)))

    return _reply(run)


class _NetPin(NamedTuple):
    number: str
    name: str
    other_name: str


def _pins_by_part(netlist: Netlist) -> Dict[str, List[_NetPin]]:
    parts: Dict[str, List[_NetPin]] = defaultdict(list)
    for ref, number in sorted(netlist.pad_nets, key=_natural):
        name = display_text(netlist.pin_names.get((ref, number), ""))
        parts[ref].append(_NetPin(number, name, name))
    return parts


def _netlist_text(netlist: Netlist) -> str:
    """The whole netlist, one line per net, then the open pins of each part."""
    nets = nets_of(netlist)
    joined = {name: keys for name, keys in nets.items() if len(keys) > 1}
    parts = _pins_by_part(netlist)
    lone = {key for keys in nets.values() if len(keys) == 1 for key in keys}
    lines = [
        f"{len(joined)} nets with two or more pins, {len(lone)} unconnected pins "
        f"on {len({ref for ref, _ in lone})} parts"
    ]
    lines += [f"{display_text(name)}: {_words(keys)}" for name, keys in sorted(joined.items())]
    for ref, pins in parts.items():
        open_ = [p for p in pins if (ref, p.number) in lone]
        if open_:
            lines.append(f"{ref}: {len(open_)} unconnected: {pin_list(open_)}")
    return "\n".join(lines)


def _compare(netlist: Netlist, expected: Any, strict: bool) -> str:
    if not isinstance(expected, list):
        raise RequestError('expected: give a list, for example [{"pins": ["J1.1", "U2.VIN"]}]')
    nets = nets_of(netlist)
    parts = _pins_by_part(netlist)
    wanted: List[Tuple[str, Set[Key], List[str]]] = []  # title, pins, pins that do not exist
    for number, net in enumerate(expected, 1):
        given = net.get("pins") if isinstance(net, dict) else None
        if not isinstance(given, list) or not given:
            raise RequestError(f"expected net {number}: pins is missing")
        keys: Set[Key] = set()
        unknown: List[str] = []
        for text in given:
            ref, pin = split_pin(text)
            if ref.startswith("#"):
                unknown.append(f"{text} is a power symbol or flag, KiCad's netlist has none")
            elif ref not in parts:
                unknown.append(f"{ref} is not in the design")
            else:
                hits = match_pins(pin, parts[ref])
                keys.update((ref, p.number) for p in hits)
                if not hits:
                    unknown.append(f'{ref} has no pin "{pin}"; its pins: {pin_list(parts[ref])}')
        name = str(net.get("name") or "").strip()
        wanted.append((name or f"net {number} ({given[0]})", keys, unknown))
    owners: Dict[Key, List[int]] = defaultdict(list)
    for index, (_title, keys, _unknown) in enumerate(wanted):
        for key in keys:
            owners[key].append(index)
    good = 0
    lines: List[str] = []
    for index, (title, keys, unknown) in enumerate(wanted):
        faults = list(unknown)
        by_net: Dict[str, Set[Key]] = defaultdict(set)
        for key in keys:
            by_net[netlist.pad_nets[key]].add(key)
        # The net that holds most of the pins is "the" net; the rest is missing from it.
        order = sorted(by_net, key=lambda n: (-len(by_net[n]), _automatic(n), n))
        if len(order) > 1:
            if len(by_net[order[0]]) == 1:
                faults.append(f"not connected to each other: {_words(keys)}")
            else:
                faults.append(f"split; {_words(by_net[order[0]])} are together on {order[0]}")
            for name in order[1:] if len(by_net[order[0]]) > 1 else []:
                where = "unconnected" if len(nets[name]) == 1 else f"on {name}"
                faults.append(f"missing {_words(by_net[name])} ({where})")
        elif keys and len(keys) == 1 and len(nets[order[0]]) == 1:
            faults.append(f"{_words(keys)} is unconnected")
        surplus = set().union(*(nets[name] for name in by_net)) - keys if by_net else set()
        others = sorted({i for key in surplus for i in owners.get(key, []) if i != index})
        if others:
            faults.append(f"joined with {', '.join(wanted[i][0] for i in others)}")
        foreign = {key for key in surplus if key not in owners}
        if foreign:
            faults.append(f"also has {_words(foreign)}, which nobody listed")
        if faults:
            lines.append(f"{title}: {'; '.join(faults)}")
        else:
            good += 1
    lines.insert(0, f"{good} of {len(wanted)} nets as intended")
    if strict:
        free = {
            name: keys
            for name, keys in sorted(nets.items())
            if len(keys) > 1 and not any(key in owners for key in keys)
        }
        lines += [f"not expected: {name}: {_words(keys)}" for name, keys in free.items()]
        if not free:
            lines.append("no other nets with two or more pins")
    return "\n".join(lines)


# -- unwire_nets -------------------------------------------------------------------


class Unwire:
    """One call of unwire_nets: which items go, which wires are cut shorter."""

    def __init__(self, sheet: Sheet, nets: List[Any], pins: List[Any]):
        self.sheet = sheet
        self.gone: Set[int] = set()  # indices in Drawing.data
        self.new: List[list] = []
        self.affected: Set[str] = set()  # KiCad nets that may change
        self.kept: List[str] = []
        if not nets and not pins:
            raise RequestError('give nets or pins, for example {"nets": ["FB"], "pins": ["R5.1"]}')
        errors: List[str] = []
        for name in nets:
            try:
                self._net(str(name))
            except RequestError as exc:
                errors.append(str(exc))
        found: List[Pin] = []
        for text in pins:
            try:
                found += _resolve(sheet.drawing, text, sheet.netlist)
            except RequestError as exc:
                errors.append(str(exc))
        if errors:
            raise RequestError("Nothing was removed, the request has errors:\n" + "\n".join(errors))
        for pin in found:
            self._pin(pin)

    def _allow(self, group: Any) -> None:
        net = self.sheet.net_at.get(group)
        if net is not None:
            self.affected.add(net)
            for keys in self._uses(group):
                self.affected.update(
                    self.sheet.netlist.pad_nets[k] for k in keys if k in self.sheet.netlist.pad_nets
                )

    def _uses(self, group: Any) -> List[List[Key]]:
        return [self.sheet.drawing.keys(p) for p in self.sheet.pins_at.get(group, [])]

    def _net(self, name: str) -> None:
        """All that draws one net on this sheet."""
        sheet, drawing = self.sheet, self.sheet.drawing
        plain = display_text(name)
        groups = {g for g, net in sheet.net_at.items() if plain in (display_text(net), _short(net))}
        groups |= set(sheet.groups_named(plain))
        if not groups:
            here = sorted(
                {display_text(net) for net in sheet.net_at.values() if len(sheet.nets[net]) > 1}
            )
            raise RequestError(f'no net "{name}" on this sheet. Nets here: {", ".join(here)}')
        groups = sheet.pieces(groups)
        for group in groups:
            self._allow(group)
            self.gone.update(drawing.wires[w].item for w in sheet.wires_at.get(group, []))
            for pin in sheet.pins_at.get(group, []):
                if pin.symbol < 0:
                    self.kept.append(f"sheet pin {drawing.title(pin)}")
                    continue
                symbol = drawing.symbols[pin.symbol]
                if symbol.power and pin.type == "power_in":
                    self.gone.add(symbol.item)
                elif symbol.power:
                    self.kept.append(f"{symbol.reference} {symbol.value}")
        for label in drawing.labels:
            if drawing.group_of(label.at) in groups:
                if label.kind == "hierarchical_label":
                    self.kept.append(f"hierarchical label {label.name}")
                elif label.kind != "directive_label":
                    self.gone.add(label.item)
        for p, item in drawing.junctions.items():
            if drawing.group_of(p) in groups:
                self.gone.add(item)

    def _pin(self, pin: Pin) -> None:
        """The wires from one pin to the next junction, pin or label."""
        drawing = self.sheet.drawing
        self._allow(drawing.group_of(pin.at))
        if pin.at in drawing.junctions:
            self.gone.add(drawing.junctions[pin.at])
        for label in drawing.labels:
            if label.at == pin.at and label.kind != "hierarchical_label":
                self.gone.add(label.item)
        for index, wire in enumerate(drawing.wires):
            if pin.at in (wire.a, wire.b) and wire.item not in self.gone:
                self._walk(index, pin.at)

    def _walk(self, index: int, start: Point) -> None:
        drawing = self.sheet.drawing
        pins = {p.at for p in drawing.all_pins()}
        labels = {label.at for label in drawing.labels}
        stops = pins | labels | set(drawing.junctions)
        while True:
            wire = drawing.wires[index]
            end = wire.b if wire.a == start else wire.a
            between = [p for p in stops - pins if inside(p, wire)]
            self.gone.add(wire.item)
            if between:
                near = min(between, key=lambda p: abs(p[0] - start[0]) + abs(p[1] - start[1]))
                self.new.append(WireManager._make_wire_sexp(_place(near), _place(end)))
                self._loosen(near, extra=1)
                return
            onward = [
                i
                for i, w in enumerate(drawing.wires)
                if end in (w.a, w.b) and w.item not in self.gone
            ]
            if end in stops or len(onward) != 1:
                self._loosen(end)
                return
            index, start = onward[0], end

    def _loosen(self, at: Point, extra: int = 0) -> None:
        """Take off a dot, label or power symbol that is left alone at *at*."""
        drawing = self.sheet.drawing
        left = [w for w in drawing.wires if w.item not in self.gone]
        ends = extra + sum((w.a == at) + (w.b == at) for w in left)
        through = sum(inside(at, w) for w in left)
        pins = [p for p in drawing.all_pins() if p.at == at]
        if at in drawing.junctions and ends + 2 * through + len(pins) < 3:
            if not (pins and through):
                self.gone.add(drawing.junctions[at])
        if ends or through:
            return
        others = [
            p
            for p in pins
            if p.symbol < 0 or not drawing.symbols[p.symbol].power or p.type != "power_in"
        ]
        if others:
            return
        for p in pins:
            self.gone.add(drawing.symbols[p.symbol].item)
        for label in drawing.labels:
            if label.at == at and label.kind in ("label", "global_label"):
                self.gone.add(label.item)

    # -- proof and reply -------------------------------------------------------------

    def fault(self, after: Netlist) -> str:
        """'' when only the named nets came apart, else what else changed."""
        before, now = self.sheet.nets, nets_of(after)
        free = (
            set().union(*(before.get(n, set()) for n in self.affected)) if self.affected else set()
        )
        origin = self.sheet.netlist.pad_nets
        lines = []
        for name, keys in before.items():
            if name not in self.affected and now.get(name) != keys:
                lines.append(f"net {name} would change ({_words(keys)})")
        for name, keys in now.items():
            came_from = {origin.get(key, "") for key in keys}
            if keys & free and len(came_from) > 1:
                lines.append(f"{name} would join {', '.join(sorted(came_from))}")
        return "; ".join(lines)

    def run(self, dry_run: bool) -> Tuple[bool, str]:
        sheet, path = self.sheet, self.sheet.path
        if not self.gone:
            return True, f"Nothing to remove on {path.name}: these pins have no wire or label"
        text = _insert(cut_items(sheet.text, self.gone), self.new)
        sexpdata.loads(text)
        with Shadow(sheet.project) as shadow:
            write_text_atomic(shadow.sheet, text, sheet.newline)
            after = _netlist(shadow.top)
        fault = self.fault(after)
        if fault:
            return False, f"Nothing was removed from {path.name}: {fault}"
        if not dry_run:
            if path.read_bytes() != sheet.bytes:
                return False, f"{path.name} was changed meanwhile; nothing was removed"
            try:
                write_text_atomic(path, text, sheet.newline)
                after = _netlist(sheet.project.top)
                fault = self.fault(after)
            except BaseException as exc:
                _restore(path, sheet.bytes)
                if not isinstance(exc, Exception):
                    raise
                return False, f"not verified: {exc}\n{path.name} was restored, nothing is removed."
            if fault:
                _restore(path, sheet.bytes)
                return False, f"{path.name} was restored, nothing is removed: {fault}"
        return True, self._report(after, dry_run)

    def _report(self, after: Netlist, dry_run: bool) -> str:
        sheet, drawing = self.sheet, self.sheet.drawing
        kinds = Counter(str(drawing.data[i][0]).replace("_", " ") for i in self.gone)
        if self.new:
            kinds["wire"] -= len(self.new)
        names = {"symbol": "power symbol"}
        parts = [
            f"{count} {names.get(kind, kind)}{'s' * (count != 1)}"
            for kind, count in sorted(kinds.items())
            if count > 0
        ]
        what = ", ".join(parts) or "part of a wire"
        if self.new:
            what += f"; {len(self.new)} wire{'s' * (len(self.new) != 1)} cut shorter"
        head = (
            f"dryRun: would remove {what} from {sheet.path.name}; checked on a copy, "
            "other nets stay the same. Nothing was written"
            if dry_run
            else f"Removed {what} from {sheet.path.name}, checked against KiCad's netlist: "
            "other nets are unchanged"
        )
        lines = [head]
        now = nets_of(after)
        for net in sorted(self.affected):
            keys = sheet.nets.get(net, set())
            pieces = {after.pad_nets.get(key, "") for key in keys}
            open_ = {key for key in keys if len(now.get(after.pad_nets.get(key, ""), ())) == 1}
            words = [f"open now: {_words(open_)}"] if open_ else []
            words += [
                f"still joined: {_words(now[name])}"
                for name in sorted(pieces)
                if len(now.get(name, ())) > 1
            ]
            lines.append(f"{display_text(net)}: {'; '.join(words)}")
        if self.kept:
            lines.append(f"kept, without a wire: {', '.join(dict.fromkeys(self.kept))}")
        return "\n".join(lines)


def unwire_nets(params: Dict[str, Any]) -> Dict[str, Any]:
    def run() -> Tuple[bool, str]:
        nets, pins = params.get("nets") or [], params.get("pins") or []
        if not isinstance(nets, list) or not isinstance(pins, list):
            raise RequestError('nets and pins are lists, for example {"nets": ["FB"]}')
        sheet = Sheet(_sheet_path(params))
        return Unwire(sheet, nets, pins).run(bool(params.get("dryRun", False)))

    return _reply(run)
