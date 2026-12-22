"""One model of a whole KiCad design: parts, pins, nets and what names them.

KiCad's netlist is the authority on what is connected, but it leaves out what an
electrical check needs: power symbols and PWR_FLAGs are not in it, nor are labels,
no-connect marks on no pin, and parts that share a reference. ``load_circuit``
therefore exports the netlist twice: once from the design as it is (net names),
and once from a temporary copy in which

* every power symbol, PWR_FLAG, unannotated part and duplicate has a reference of
  its own, and
* a one-pin probe symbol sits on every label and every no-connect mark,

so that KiCad itself says which net each of them is on. Nothing is guessed from
coordinates and the design's own files are only read.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
import uuid as uuid_module
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from utils.file_io import read_text_preserve_newline
from utils.kicad_cli import resolve_kicad_cli
from utils.sheet_tree import instance_paths
from utils.subprocess_flags import windows_no_console_flags

logger = logging.getLogger("kicad_interface")

LABEL_KINDS = ("label", "global_label", "hierarchical_label", "directive_label")


class CircuitError(Exception):
    """The design cannot be read; the text goes to the caller."""


# --------------------------------------------------------------------------- #
# S-expressions: fast enough for large sheets, and writable again
# --------------------------------------------------------------------------- #


class Quoted(str):
    """An atom that was quoted in the file, so that it is written quoted again."""


_TOKEN = re.compile(r'"((?:[^"\\]|\\.)*)"|([()])|([^\s()"]+)', re.S)
_ESCAPE = re.compile(r"\\(.)", re.S)
_ESCAPED = {"n": "\n", "r": "\r", "t": "\t"}


def _unescape(raw: str) -> str:
    if "\\" not in raw:
        return raw
    return _ESCAPE.sub(lambda m: _ESCAPED.get(m.group(1), m.group(1)), raw)


def parse(text: str) -> List[Any]:
    """The one S-expression in *text* as nested lists."""
    stack: List[List[Any]] = [[]]
    for m in _TOKEN.finditer(text):
        quoted, paren, bare = m.groups()
        if paren == "(":
            stack.append([])
        elif paren == ")":
            if len(stack) == 1:
                raise ValueError("unexpected ')'")
            done = stack.pop()
            stack[-1].append(done)
        elif bare is not None:
            stack[-1].append(bare)
        else:
            stack[-1].append(Quoted(_unescape(quoted)))
    if len(stack) != 1 or len(stack[0]) != 1 or not isinstance(stack[0][0], list):
        raise ValueError("unbalanced parentheses")
    return stack[0][0]


def write(node: Any) -> str:
    out: List[str] = []

    def emit(item: Any) -> None:
        if isinstance(item, list):
            out.append("(")
            for child in item:
                emit(child)
            out.append(")\n")
        elif isinstance(item, Quoted):
            text = item.replace("\\", "\\\\").replace('"', '\\"')
            out.append('"' + text.replace("\n", "\\n").replace("\r", "\\r") + '" ')
        else:
            out.append(str(item) + " ")

    emit(node)
    return "".join(out)


def kids(node: Any, tag: str) -> List[List[Any]]:
    return [c for c in node if isinstance(c, list) and c and c[0] == tag]


def kid(node: Any, tag: str) -> Optional[List[Any]]:
    for c in node:
        if isinstance(c, list) and c and c[0] == tag:
            return c
    return None


def value_of(node: Any, tag: str, default: str = "") -> str:
    c = kid(node, tag)
    return str(c[1]) if c is not None and len(c) > 1 and isinstance(c[1], str) else default


def _properties(node: Any) -> Dict[str, List[Any]]:
    return {str(p[1]): p for p in kids(node, "property") if len(p) > 2}


# --------------------------------------------------------------------------- #
# The model
# --------------------------------------------------------------------------- #


@dataclass(eq=False)
class Pin:
    part: "Part"
    num: str
    name: str
    type: str
    marked: bool  # carries a no-connect mark
    net: "Net"

    @property
    def label(self) -> str:
        """``U1.4 IO4``; the name is left out where it says nothing."""
        plain = self.name in ("", "~", self.num) or self.name.lower().startswith("pin_")
        return f"{self.part.ref}.{self.num}" + ("" if plain else f" {clean_name(self.name)}")


@dataclass(eq=False)
class Part:
    ref: str
    value: str
    footprint: str
    lib_id: str
    description: str
    keywords: str
    sheet: str  # sheet path as KiCad shows it: "/", "/Power/"
    file: str
    at: Tuple[float, float]
    dnp: bool
    on_board: bool
    in_bom: bool
    simulated: bool
    uuid: str
    unit: int = 1
    fields: Dict[str, str] = field(default_factory=dict)
    pins: List[Pin] = field(default_factory=list)

    @property
    def lib(self) -> str:
        return self.lib_id.split(":", 1)[0] if ":" in self.lib_id else ""

    @property
    def symbol(self) -> str:
        return self.lib_id.split(":", 1)[-1]

    @property
    def prefix(self) -> str:
        return re.sub(r"[\d?].*$", "", self.ref)


@dataclass
class Label:
    kind: str
    text: str
    sheet: str
    at: Tuple[float, float]


@dataclass
class PowerSymbol:
    name: str
    lib_id: str
    sheet: str
    at: Tuple[float, float]
    is_flag: bool
    ref: str


@dataclass(eq=False)
class Net:
    name: str
    pins: List[Pin] = field(default_factory=list)
    symbols: List[PowerSymbol] = field(default_factory=list)
    labels: List[Label] = field(default_factory=list)

    @property
    def short(self) -> str:
        """The name without its sheet path."""
        return self.name.rsplit("/", 1)[-1] if self.named else self.name

    @property
    def named(self) -> bool:
        return not self.name.startswith(("Net-(", "unconnected-("))

    @property
    def flagged(self) -> bool:
        return any(s.is_flag for s in self.symbols)

    @property
    def names(self) -> List[str]:
        """Every name given to this net by a power symbol or a label."""
        found = [s.name for s in self.symbols if not s.is_flag]
        found += [x.text for x in self.labels if x.kind != "directive_label"]
        return list(dict.fromkeys(found + ([self.short] if self.named else [])))


@dataclass
class StrayMark:
    sheet: str
    file: str
    at: Tuple[float, float]


@dataclass
class Circuit:
    root: Path
    parts: List[Part]
    nets: List[Net]
    stray_marks: List[StrayMark]
    sheets: List[str]
    #: reference -> places, for references used by more than one part
    duplicates: Dict[str, List[Part]]
    #: sheet file -> the sheet paths it is used at
    uses: Dict[str, List[str]] = field(default_factory=dict)
    unlinked: bool = False  # the sheet belongs to no root; only it was read


_KICAD_ESCAPES = {
    **{"slash": "/", "backslash": "\\", "lt": "<", "gt": ">", "colon": ":", "dblquote": '"'},
    **{"quote": "'", "space": " ", "bar": "|", "brace": "{", "tab": " ", "return": " "},
}


def clean_name(name: str) -> str:
    """``~{RST}`` -> ``~RST``, ``V_{IN}`` -> ``VIN``, ``PA1{slash}TX`` -> ``PA1/TX``."""
    name = re.sub(r"(?<![~_^])\{(\w+)\}", lambda m: _KICAD_ESCAPES.get(m[1], m[0]), name)
    return re.sub(r"[_^]\{([^}]*)\}", r"\1", name).replace("~{", "~").replace("}", "")


# --------------------------------------------------------------------------- #
# Reading the sheets and writing the marked copy
# --------------------------------------------------------------------------- #

_PROBE_ID = "zz_probe:P"
_PROBE_SYMBOL = (
    f'(symbol "{_PROBE_ID}" (pin_numbers (hide yes)) (pin_names (offset 0) (hide yes)) '
    "(exclude_from_sim no) (in_bom yes) (on_board yes) "
    '(property "Reference" "ZQ" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
    '(property "Value" "P" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
    '(property "Footprint" "" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
    '(property "Datasheet" "" (at 0 0 0) (effects (font (size 1.27 1.27)))) '
    '(symbol "P_1_1" (pin passive line (at 0 0 0) (length 0) '
    '(name "~" (effects (font (size 1.27 1.27)))) '
    '(number "1" (effects (font (size 1.27 1.27)))))))'
)


#: A label that names a bus: ``D[0..7]``, ``USB{DP DM}``, ``CAN1{CAN}``.
_BUS = re.compile(r"\[\d+\.\.\d+\]|(?<![~_^])\{(?!(?:%s)\})[^}]*\}" % "|".join(_KICAD_ESCAPES))


@dataclass
class _Use:
    """One use of a sheet file in the hierarchy."""

    path: str  # /root-uuid/block-uuid...
    human: str  # /Power/


def _point(node: Any) -> Tuple[float, float]:
    at = kid(node, "at")
    if at is None or len(at) < 3:
        return 0.0, 0.0
    return round(float(at[1]), 4), round(float(at[2]), 4)


class _Reader:
    def __init__(self, root: Path):
        self.root = root
        self.trees: Dict[Path, List[Any]] = {}
        self.uses: Dict[Path, List[_Use]] = {}
        self.order: List[Path] = []
        self.human: List[str] = []
        self.parts: Dict[str, Part] = {}  # by the reference in the copy
        self.symbols: Dict[str, PowerSymbol] = {}
        self.labels: Dict[str, Label] = {}
        self.marks: Dict[str, StrayMark] = {}
        self.names: Dict[str, str] = {}  # reference in the copy -> original
        self.count = 0
        self.project = ""

    # -- hierarchy ---------------------------------------------------------- #

    def load(self) -> None:
        self._walk(self.root.resolve(), "", "/", frozenset())

    def _tree(self, path: Path) -> Optional[List[Any]]:
        if path not in self.trees:
            try:
                text, _ = read_text_preserve_newline(path)
                tree = parse(text)
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                if path == self.root.resolve():
                    raise CircuitError(f"{path} cannot be read: {exc}") from exc
                return None
            self.trees[path] = tree
            self.uses[path] = []
            self.order.append(path)
        return self.trees[path]

    def _walk(self, path: Path, above: str, human: str, seen: frozenset) -> None:
        tree = self._tree(path)
        if tree is None or path in seen:
            return
        chain = above or "/" + value_of(tree, "uuid")
        self.uses[path].append(_Use(chain, human))
        self.human.append(human)
        for sheet in kids(tree, "sheet"):
            props = _properties(sheet)
            file = props.get("Sheetfile") or props.get("Sheet file")
            name = props.get("Sheetname") or props.get("Sheet name")
            if file is None or not file[2]:
                continue
            title = str(name[2]) if name else str(file[2])
            self._walk(
                (path.parent / str(file[2])).resolve(),
                f"{chain}/{value_of(sheet, 'uuid')}",
                f"{human}{title}/",
                seen | {path},
            )

    # -- the marked copy ---------------------------------------------------- #

    def _new(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def _instances(self, symbol: List[Any], use: _Use) -> Tuple[str, int, Optional[List[Any]]]:
        """Reference, unit and instance node of a placed symbol in one use of its sheet."""
        instances = kid(symbol, "instances")
        for project in kids(instances, "project") if instances else []:
            if len(project) > 1 and self.project and project[1] not in (self.project, ""):
                continue
            for path in kids(project, "path"):
                if len(path) > 1 and path[1] == use.path:
                    unit = value_of(path, "unit", value_of(symbol, "unit", "1"))
                    return value_of(path, "reference"), int(unit), path
        props = _properties(symbol)
        ref = str(props["Reference"][2]) if "Reference" in props else ""
        return ref, int(value_of(symbol, "unit", "1")), None

    def mark(self, folder: Path) -> Path:
        """Write the copy into *folder*; returns its root sheet."""
        root = self.root.resolve()
        files = {p: (p.name if p == root else f"s{i}_{p.name}") for i, p in enumerate(self.order)}
        pro = root.with_suffix(".kicad_pro")
        if pro.is_file():
            shutil.copyfile(pro, folder / pro.name)
            self.project = root.stem
        taken: Dict[Tuple[str, int], str] = {}
        for path in self.order:
            tree = [c for c in self.trees[path]]
            libs = {str(s[1]): s for s in kids(kid(tree, "lib_symbols") or [], "symbol")}
            for i, item in enumerate(tree):
                if not isinstance(item, list) or not item:
                    continue
                if item[0] == "symbol":
                    tree[i] = self._symbol(item, path, libs, taken)
                elif item[0] == "sheet":
                    tree[i] = self._sheet(item, path, files)
            tree += list(self._probes(tree, path))
            for i, item in enumerate(tree):
                if isinstance(item, list) and item and item[0] == "lib_symbols":
                    tree[i] = item + [parse(_PROBE_SYMBOL)]
            (folder / files[path]).write_text(write(tree), encoding="utf-8")
        return folder / files[root]

    def _sheet(self, sheet: List[Any], path: Path, files: Dict[Path, str]) -> List[Any]:
        out: List[Any] = []
        for item in sheet:
            if isinstance(item, list) and item[0] == "property" and len(item) > 2:
                if item[1] in ("Sheetfile", "Sheet file"):
                    target = (path.parent / str(item[2])).resolve()
                    if target in files:
                        item = [item[0], item[1], Quoted(files[target]), *item[3:]]
            elif isinstance(item, list) and item[0] in ("on_board", "in_bom"):
                item = [item[0], "yes"]
            out.append(item)
        return out

    def _symbol(
        self,
        symbol: List[Any],
        path: Path,
        libs: Dict[str, List[Any]],
        taken: Dict[Tuple[str, int], str],
    ) -> List[Any]:
        lib_id = value_of(symbol, "lib_id")
        definition = libs.get(value_of(symbol, "lib_name")) or libs.get(lib_id) or []
        power = kid(definition, "power") is not None
        props = _properties(symbol)
        text = {k: str(v[2]) for k, v in props.items()}
        lib_text = {k: str(v[2]) for k, v in _properties(definition).items()}
        entries: List[Any] = []
        first = ""
        for use in self.uses[path]:
            ref, unit, _ = self._instances(symbol, use)
            uid = value_of(symbol, "uuid")
            is_flag = power and "PWR_FLAG" in (text.get("Value", ""), lib_id.split(":")[-1])
            hidden = ref.startswith("#")
            name = ref
            if hidden or power:
                name = self._new("ZZP")
            elif not ref or ref.endswith("?") or not re.search(r"\d$", ref):
                name = self._new("ZZU")
            elif taken.get((ref, unit), uid + use.path) != uid + use.path:
                name = self._new("ZZD")
            else:
                taken[(ref, unit)] = uid + use.path
            self.names[name] = ref
            at = _point(symbol)
            if power:
                shown = text.get("Value", "")
                self.symbols[name] = PowerSymbol(shown, lib_id, use.human, at, is_flag, ref)
            elif not hidden and name not in self.parts:
                self.parts[name] = Part(
                    ref=ref or "?",
                    value=text.get("Value", ""),
                    footprint=text.get("Footprint", ""),
                    lib_id=lib_id,
                    description=text.get("Description") or lib_text.get("Description", ""),
                    keywords=lib_text.get("ki_keywords", ""),
                    sheet=use.human,
                    file=str(path),
                    at=at,
                    dnp=value_of(symbol, "dnp") == "yes",
                    on_board=value_of(symbol, "on_board", "yes") == "yes",
                    in_bom=value_of(symbol, "in_bom", "yes") == "yes",
                    simulated=any(k.startswith("Sim.") for k in text) and not text.get("Footprint"),
                    uuid=uid,
                    unit=unit,
                    fields=text,
                )
            first = first or name
            entries.append(
                [
                    "path",
                    Quoted(use.path),
                    ["reference", Quoted(name)],
                    ["unit", str(unit)],
                ]
            )
        out: List[Any] = []
        for item in symbol:
            if isinstance(item, list) and item:
                if item[0] == "instances":
                    continue
                if item[0] in ("on_board", "in_bom"):
                    item = [item[0], "yes"]
                elif item[0] == "property" and item[1] == "Reference" and first:
                    item = [item[0], item[1], Quoted(first), *item[3:]]
            out.append(item)
        project = self.project or self.root.resolve().stem
        out.append(["instances", ["project", Quoted(project), *entries]])
        return out

    def _probes(self, tree: List[Any], path: Path) -> Iterator[List[Any]]:
        for item in list(tree):
            if not isinstance(item, list) or not item:
                continue
            if item[0] not in LABEL_KINDS[:3] and item[0] != "no_connect":
                continue
            at = _point(item)
            if item[0] != "no_connect":
                if _BUS.search(str(item[1])):
                    continue
                # Without a junction a pin in the middle of a wire is not on it.
                spot = ["at", f"{at[0]:g}", f"{at[1]:g}"]
                yield ["junction", spot, ["uuid", Quoted(str(uuid_module.uuid4()))]]
            names = []
            for use in self.uses[path]:
                name = self._new("ZQ")
                names.append((use, name))
                if item[0] == "no_connect":
                    self.marks[name] = StrayMark(use.human, str(path), at)
                else:
                    self.labels[name] = Label(item[0], str(item[1]), use.human, at)
            yield self._probe(at, names)

    def _probe(self, at: Tuple[float, float], names: List[Tuple[_Use, str]]) -> List[Any]:
        project = self.project or self.root.resolve().stem
        entries = [
            ["path", Quoted(use.path), ["reference", Quoted(name)], ["unit", "1"]]
            for use, name in names
        ]
        first = names[0][1] if names else "ZQ0"
        return [
            "symbol",
            ["lib_id", Quoted(_PROBE_ID)],
            ["at", f"{at[0]:g}", f"{at[1]:g}", "0"],
            ["unit", "1"],
            ["exclude_from_sim", "no"],
            ["in_bom", "yes"],
            ["on_board", "yes"],
            ["dnp", "no"],
            ["uuid", Quoted(str(uuid_module.uuid4()))],
            ["property", Quoted("Reference"), Quoted(first), ["at", "0", "0", "0"]],
            ["property", Quoted("Value"), Quoted("P"), ["at", "0", "0", "0"]],
            ["instances", ["project", Quoted(project), *entries]],
        ]


# --------------------------------------------------------------------------- #
# Netlists
# --------------------------------------------------------------------------- #


def _export(kicad_cli: str, schematic: Path, out: Path, timeout: int) -> List[Any]:
    try:
        run = subprocess.run(
            [kicad_cli, "sch", "export", "netlist", "--format", "kicadsexpr"]
            + ["--output", str(out), str(schematic)],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            creationflags=windows_no_console_flags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CircuitError(f"kicad-cli could not export the netlist: {exc}") from exc
    if run.returncode != 0 or not out.is_file():
        detail = (run.stderr or run.stdout).strip()[-300:]
        raise CircuitError(f"kicad-cli could not export the netlist: {detail}")
    try:
        return parse(out.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise CircuitError(f"KiCad's netlist cannot be read: {exc}") from exc


def _nodes(netlist: List[Any]) -> Iterator[Tuple[str, List[List[Any]]]]:
    for net in kids(kid(netlist, "nets") or [], "net"):
        yield value_of(net, "name"), kids(net, "node")


def _pin_name(node: List[Any], num: str) -> str:
    """KiCad 10 writes ``NAME_NUMBER``, older releases ``NAME``."""
    name = value_of(node, "pinfunction")
    if name == num:
        return ""
    return name[: -len(num) - 1] if name.endswith("_" + num) else name


def load_circuit(schematic: Path, kicad_cli: Optional[str] = None, timeout: int = 120) -> Circuit:
    """The design *schematic* belongs to, read from its root sheet."""
    schematic = Path(schematic)
    if not schematic.is_file():
        raise CircuitError(f"schematic not found: {schematic}")
    cli = kicad_cli or resolve_kicad_cli()
    if not cli:
        raise CircuitError("not verified: kicad-cli was not found (set KICAD_CLI to its path)")
    found, _ = instance_paths(schematic)
    root = found or schematic
    reader = _Reader(root)
    reader.load()
    with tempfile.TemporaryDirectory(prefix="kicad-circuit-") as tmp:
        folder = Path(tmp) / "copy"
        folder.mkdir()
        copy = reader.mark(folder)
        with ThreadPoolExecutor(max_workers=2) as pool:
            original = pool.submit(_export, cli, root, Path(tmp) / "a.net", timeout)
            marked = pool.submit(_export, cli, copy, Path(tmp) / "b.net", timeout)
            names_net, full_net = original.result(), marked.result()
    circuit = _build(reader, names_net, full_net, root)
    circuit.unlinked = found is None
    return circuit


def _build(reader: _Reader, names_net: List[Any], full_net: List[Any], root: Path) -> Circuit:
    names: Dict[Tuple[str, str], str] = {}
    for name, nodes in _nodes(names_net):
        for node in nodes:
            names[(value_of(node, "ref"), value_of(node, "pin"))] = name

    nets: List[Net] = []
    marks_used = set()
    for name, nodes in _nodes(full_net):
        net = Net(name)
        votes: Dict[str, int] = {}
        for node in nodes:
            ref, num = value_of(node, "ref"), value_of(node, "pin")
            if ref in reader.symbols:
                net.symbols.append(reader.symbols[ref])
            elif ref in reader.labels:
                net.labels.append(reader.labels[ref])
            elif ref in reader.marks:
                if len(nodes) > 1:
                    marks_used.add(ref)
            elif ref in reader.parts:
                part = reader.parts[ref]
                kind, _, extra = value_of(node, "pintype").partition("+")
                pin_name = _pin_name(node, num)
                pin = Pin(part, num, pin_name, kind, "no_connect" in extra, net)
                part.pins.append(pin)
                net.pins.append(pin)
                if reader.names.get(ref) == ref and (ref, num) in names:
                    votes[names[(ref, num)]] = votes.get(names[(ref, num)], 0) + 1
        if votes:
            net.name = max(votes, key=lambda n: votes[n])
        elif net.symbols or net.labels:
            net.name = net.names[0] if net.names else name
        if net.pins or net.symbols or net.labels:
            nets.append(net)

    parts = list(reader.parts.values())
    by_ref: Dict[str, List[Part]] = {}
    for name, part in reader.parts.items():
        if name != part.ref and not name.startswith("ZZD"):
            continue
        by_ref.setdefault(part.ref, []).append(part)
    stray = [m for name, m in reader.marks.items() if name not in marks_used]
    return Circuit(
        root=root,
        parts=parts,
        nets=nets,
        stray_marks=stray,
        sheets=reader.human,
        duplicates={r: ps for r, ps in by_ref.items() if len(ps) > 1},
        uses={str(p): [u.human for u in used] for p, used in reader.uses.items()},
    )
