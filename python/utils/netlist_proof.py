"""Prove that an edit of a schematic leaves KiCad's netlist as it was.

``prove`` exports KiCad's netlist of the root sheet twice: from the files on disk,
and from a temporary copy of the whole sheet tree that holds the planned texts.
Nothing in the project changes until the caller writes. Pins must stay in the same
groups; net names may differ unless ``names`` is set.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Collection, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple

from utils.file_io import write_text_atomic
from utils.kicad_cli import resolve_kicad_cli
from utils.kicad_netlist import Netlist, export_netlist
from utils.sheet_tree import _real_key, root_candidates, sheet_chains, sheet_tree

PinName = Tuple[str, str]


@dataclass
class Proof:
    #: True: compared and equal. False: compared and different. None: not compared.
    same: Optional[bool]
    #: Why it was not compared.
    reason: str = ""
    differences: List[str] = field(default_factory=list)
    before: Optional[Netlist] = None
    after: Optional[Netlist] = None
    pins: int = 0
    nets: int = 0

    @property
    def line(self) -> str:
        if self.same:
            return f"KiCad's netlist is unchanged ({self.pins} pins in {self.nets} nets)."
        if self.same is None:
            return f"not verified: {self.reason}"
        return "KiCad's netlist would change: " + "; ".join(self.differences)


def root_of(sheet: Path) -> Path:
    """The root schematic of *sheet*'s project, or the sheet itself."""
    for root in root_candidates(Path(sheet)):
        if sheet_chains(root, Path(sheet)):
            return root
    return Path(sheet)


def pin_groups(netlist: Netlist) -> Set[FrozenSet[PinName]]:
    groups: Dict[str, Set[PinName]] = {}
    for pin, net in netlist.pad_nets.items():
        groups.setdefault(net, set()).add(pin)
    return {frozenset(g) for g in groups.values()}


def _names(pins: Set[PinName], limit: int = 6) -> str:
    shown = [f"{r}.{n}" for r, n in sorted(pins)]
    more = f" and {len(shown) - limit} more" if len(shown) > limit else ""
    return ", ".join(shown[:limit]) + more


def differences(before: Netlist, after: Netlist, names: bool = False, limit: int = 6) -> List[str]:
    """What changed, in words; [] when the pins are grouped as before."""
    old = pin_groups(before)
    new = pin_groups(after)
    out: List[str] = []
    gone = set(before.pad_nets) - set(after.pad_nets)
    extra = set(after.pad_nets) - set(before.pad_nets)
    if gone:
        out.append(f"pins missing: {_names(gone)}")
    if extra:
        out.append(f"pins added: {_names(extra)}")
    now = {pin: group for group in new for pin in group}
    was = {pin: group for group in old for pin in group}
    for group in sorted(old - new, key=sorted):
        pieces = {now[p] & group for p in group if p in now}
        if len(pieces) > 1:
            parts = sorted(pieces, key=lambda g: (-len(g), sorted(g)))
            name = before.pad_nets[sorted(group)[0]]
            out.append(f"net {name} falls apart: " + " | ".join(_names(set(p)) for p in parts))
    for group in sorted(new - old, key=sorted):
        joined = sorted({before.pad_nets[p] for p in group if p in was})
        if len(joined) > 1:
            out.append("nets are joined: " + " + ".join(joined))
    if names and not out:
        renamed = sorted(
            {
                f"{before.pad_nets[p]} -> {after.pad_nets[p]}"
                for p in before.pad_nets
                if before.pad_nets[p] != after.pad_nets.get(p)
            }
        )
        if renamed:
            out.append("nets are renamed: " + ", ".join(renamed))
    if len(out) > limit:
        out = out[:limit] + [f"{len(out) - limit} more differences"]
    return out


def _mirror(root: Path, texts: Mapping[Path, str], folder: Path) -> Path:
    """Copy the project's sheets to *folder*, with *texts* in place; the copied root."""
    planned = {_real_key(p): t for p, t in texts.items()}
    files = {_real_key(p): Path(os.path.realpath(p)) for p in sheet_tree(root)}
    files.update({_real_key(p): Path(os.path.realpath(p)) for p in texts})
    base = Path(os.path.commonpath([str(p.parent) for p in files.values()]))
    for key, path in files.items():
        target = folder / path.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        if key in planned:
            target.write_text(planned[key], encoding="utf-8", newline="")
        else:
            shutil.copyfile(path, target)
    real_root = Path(os.path.realpath(root))
    copied = folder / real_root.relative_to(base)
    for project in real_root.parent.glob("*.kicad_pro"):
        shutil.copyfile(project, copied.parent / project.name)
    return copied


def prove(
    root: Path,
    texts: Mapping[Path, str],
    names: bool = False,
    ignore: Collection[str] = (),
) -> Proof:
    """Compare KiCad's netlist of *root* now and with *texts* written.

    Pins of the parts in *ignore* (deleted ones) are left out on both sides.
    """
    cli = resolve_kicad_cli()
    if not cli:
        return Proof(None, "kicad-cli was not found")
    with tempfile.TemporaryDirectory(prefix="kicad-proof-") as tmp:
        copied = _mirror(Path(root), texts, Path(tmp))
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(export_netlist, cli, str(p)) for p in (root, copied)]
            before, after = (j.result() for j in jobs)
    if before is None:
        return Proof(None, "KiCad could not read the schematic as it was before this edit")
    if after is None:
        return Proof(False, differences=["KiCad cannot read the edited sheet"], before=before)
    if ignore:
        for netlist in (before, after):
            netlist.pad_nets = {p: n for p, n in netlist.pad_nets.items() if p[0] not in ignore}
    changed = differences(before, after, names)
    return Proof(
        not changed,
        differences=changed,
        before=before,
        after=after,
        pins=len(after.pad_nets),
        nets=len(pin_groups(after)),
    )


def write_all(texts: Mapping[Path, Tuple[str, str]]) -> None:
    """Write ``{path: (text, newline)}``: all of them, or none."""
    old: Dict[Path, Optional[bytes]] = {}
    try:
        for path, (text, newline) in texts.items():
            old[path] = path.read_bytes() if path.exists() else None
            write_text_atomic(path, text, newline)
    except Exception:
        for path, content in old.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        raise
