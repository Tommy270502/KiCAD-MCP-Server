"""KiCad's netlist of the whole project a sheet belongs to.

A net can cross sheets, so a sub-sheet exported alone gives wrong nets. Every
tool that reports connectivity asks here: the export runs on the project's root
schematic and costs about 0.2 s.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from utils.kicad_cli import resolve_kicad_cli
from utils.kicad_netlist import Netlist, export_netlist
from utils.sheet_tree import instance_paths, sheet_info

# KiCad's EscapeString / UnescapeString: characters with a meaning in its file
# formats are stored as {name}.
_ESCAPES = {
    "slash": "/",
    "backslash": "\\",
    "dblquote": '"',
    "quote": "'",
    "lt": "<",
    "gt": ">",
    "bar": "|",
    "comma": ",",
    "colon": ":",
    "space": " ",
    "dollar": "$",
    "tab": "\t",
    "return": "\n",
    "brace": "{",
}
_ESCAPE_RE = re.compile(r"\{(" + "|".join(_ESCAPES) + r")\}")

Pin = Tuple[str, str]


def plain_net_name(name: str) -> str:
    """A net name as KiCad shows it: ``Net-(U2-ADC7{slash}PB6)`` -> ``Net-(U2-ADC7/PB6)``."""
    return _ESCAPE_RE.sub(lambda m: _ESCAPES[m.group(1)], name)


@dataclass
class ProjectNets:
    """The netlist, or why there is none (``problem``)."""

    #: The schematic the netlist was exported from.
    root: Path
    netlist: Optional[Netlist] = None
    problem: str = ""
    #: Whether *root* is another file than the sheet that was asked about.
    is_sub_sheet: bool = False
    #: net name (plain) -> its pins, in KiCad's order
    nets: Dict[str, List[Pin]] = field(default_factory=dict)
    #: pin -> net name (plain)
    pin_nets: Dict[Pin, str] = field(default_factory=dict)

    def net_of(self, reference: str, pin: str) -> Optional[str]:
        """The net of a pin; None when it is open or not in the netlist."""
        name = self.pin_nets.get((reference, pin))
        return None if name is None or name.startswith("unconnected-(") else name


def project_root(schematic_path: Path) -> Path:
    """The root schematic of the project that uses this sheet, or the sheet itself."""
    root, _paths = instance_paths(Path(schematic_path))
    return root or Path(schematic_path)


def project_nets(schematic_path: Path) -> ProjectNets:
    """The nets of the project *schematic_path* belongs to, from kicad-cli."""
    path = Path(schematic_path)
    root = project_root(path)
    out = ProjectNets(root=root, is_sub_sheet=root.resolve() != path.resolve())
    cli = resolve_kicad_cli()
    if cli is None:
        out.problem = "kicad-cli not found"
        return out
    out.netlist = export_netlist(cli, str(root))
    if out.netlist is None:
        out.problem = f"kicad-cli could not export the netlist of {root.name}"
        return out
    out.nets = {plain_net_name(name): [] for name in out.netlist.net_names}
    for pin, name in out.netlist.pad_nets.items():
        plain = plain_net_name(name)
        out.nets.setdefault(plain, []).append(pin)
        out.pin_nets[pin] = plain
    return out


def sheet_references(schematic_path: Path) -> frozenset:
    """Every reference used on one sheet, all its instances included."""
    info = sheet_info(Path(schematic_path))
    return info.references if info else frozenset()
