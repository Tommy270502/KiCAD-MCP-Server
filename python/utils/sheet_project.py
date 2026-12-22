"""All sheets of a design, with their names and their place in the hierarchy."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from utils.netlist_proof import root_of
from utils.sheet_model import Item, Sheet
from utils.sheet_tree import _real_key


@dataclass(eq=False)
class Use:
    """One use of a sheet file in the design."""

    sheet: Sheet
    #: /<root uuid>/<block uuid>/..., as KiCad files it in the symbols
    chain: str
    #: "/" for the root, else "/Power" or "/Power/Rails"
    name: str
    parent: Optional["Use"] = None
    block: Optional[Item] = None  # this use's sheet block on the parent
    children: List["Use"] = field(default_factory=list)

    @property
    def path(self) -> Path:
        return self.sheet.path or Path()

    def ancestors(self) -> List["Use"]:
        """This use, its parent, ... up to the root."""
        line: List[Use] = [self]
        while line[-1].parent is not None:
            line.append(line[-1].parent)
        return line

    def walk(self) -> Iterator["Use"]:
        yield self
        for child in self.children:
            yield from child.walk()


class Project:
    """The design that *sheet* belongs to, read from its root."""

    def __init__(self, sheet: Path, texts: Optional[Dict[Path, str]] = None) -> None:
        self.root_path = root_of(Path(sheet))
        self.sheets: Dict[str, Sheet] = {}
        self._texts = {_real_key(p): t for p, t in (texts or {}).items()}
        root = self._sheet(self.root_path)
        if root is None:
            raise FileNotFoundError(f"Schematic not found: {self.root_path}")
        self.root = Use(root, f"/{root.uuid}" if root.uuid else "/", "/")
        self._descend(self.root, {_real_key(self.root_path)})

    def _sheet(self, path: Path) -> Optional[Sheet]:
        key = _real_key(path)
        if key not in self.sheets:
            if key in self._texts:
                self.sheets[key] = Sheet(self._texts[key], path)
            elif path.is_file():
                self.sheets[key] = Sheet.load(path)
            else:
                return None
        return self.sheets[key]

    def _descend(self, use: Use, above: set) -> None:
        for block in use.sheet.blocks:
            child_path = use.path.parent / block.file
            key = _real_key(child_path)
            if not block.file or key in above:
                continue
            child = self._sheet(child_path)
            if child is None:
                continue
            child_use = Use(
                child,
                f"{use.chain.rstrip('/')}/{block.uuid}",
                f"{use.name.rstrip('/')}/{block.name}",
                use,
                block,
            )
            use.children.append(child_use)
            self._descend(child_use, above | {key})

    @property
    def uses(self) -> List[Use]:
        return list(self.root.walk())

    def uses_of(self, path: Path) -> List[Use]:
        key = _real_key(Path(path))
        return [u for u in self.uses if _real_key(u.path) == key]

    def label_of(self, path: Path) -> str:
        """How to name a sheet in a reply: ``/Power (power.kicad_sch)``."""
        names = [u.name for u in self.uses_of(path)]
        return f"{' and '.join(names) or 'unlinked'} ({Path(path).name})"

    def named_in_parents(self, path: Path) -> Dict[str, Tuple[Use, Item]]:
        """Pin names on the blocks that use *path*: name -> (parent use, block)."""
        found: Dict[str, Tuple[Use, Item]] = {}
        for use in self.uses_of(path):
            if use.parent is None or use.block is None:
                continue
            for pin in use.block.pins:
                found.setdefault(pin.name, (use.parent, use.block))
        return found
