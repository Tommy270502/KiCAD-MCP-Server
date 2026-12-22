"""Small hand-written schematic sheets that KiCad reads, for the sheet tool tests.

Parts: "R" (two pins, (0, +-3.81)), "U" (a 2x2 pin block: 1 A and 2 B left, 3 C and
4 D right, at +-7.62 / +-2.54), "OP" (two units with the pins IN/OUT each), and the
power symbols GND, +3V3 and PWR_FLAG (pin at the origin).
"""

import json
import shutil
import uuid as uuid_module
from pathlib import Path

import pytest

ROOT = "aaaa0000-0000-0000-0000-000000000001"
needs_kicad = pytest.mark.skipif(not shutil.which("kicad-cli"), reason="kicad-cli not found")


def _pin(kind, x, y, angle, name, number):
    return (
        f"(pin {kind} line (at {x} {y} {angle}) (length 2.54) "
        f'(name "{name}" (effects (font (size 1.27 1.27)))) '
        f'(number "{number}" (effects (font (size 1.27 1.27)))))'
    )


def _box(x0, y0, x1, y1):
    return (
        f"(rectangle (start {x0} {y0}) (end {x1} {y1}) "
        "(stroke (width 0.254) (type default)) (fill (type none)))"
    )


def _power(name, kind="power_in"):
    return (
        f'(symbol "power:{name}" (power) (in_bom yes) (on_board yes) '
        f'(property "Reference" "#PWR" (at 0 0 0)) (property "Value" "{name}" (at 0 0 0)) '
        f'(symbol "{name}_1_1" {_pin(kind, 0, 0, 90, "~", 1).replace("2.54", "0")}))'
    )


DEFINITIONS = {
    "R": '(symbol "Demo:R" (in_bom yes) (on_board yes) (property "Reference" "R" (at 0 0 0)) '
    f'(property "Value" "R" (at 0 0 0)) (symbol "R_0_1" {_box(-1.016, -2.54, 1.016, 2.54)}) '
    f'(symbol "R_1_1" {_pin("passive", 0, 3.81, 270, "~", 1)} '
    f'{_pin("passive", 0, -3.81, 90, "~", 2)}))',
    "U": '(symbol "Demo:U" (in_bom yes) (on_board yes) (property "Reference" "U" (at 0 0 0)) '
    f'(property "Value" "U" (at 0 0 0)) (symbol "U_0_1" {_box(-5.08, -5.08, 5.08, 5.08)}) '
    f'(symbol "U_1_1" {_pin("passive", -7.62, 2.54, 0, "A", 1)} '
    f'{_pin("passive", -7.62, -2.54, 0, "B", 2)} {_pin("passive", 7.62, 2.54, 180, "C", 3)} '
    f'{_pin("passive", 7.62, -2.54, 180, "D", 4)}))',
    "OP": '(symbol "Demo:OP" (in_bom yes) (on_board yes) (property "Reference" "U" (at 0 0 0)) '
    '(property "Value" "OP" (at 0 0 0)) '
    + " ".join(
        f'(symbol "OP_{u}_1" {_box(-5.08, -2.54, 5.08, 2.54)} '
        f'{_pin("passive", -7.62, 0, 0, "IN", 2 * u - 1)} '
        f'{_pin("passive", 7.62, 0, 180, "OUT", 2 * u)})'
        for u in (1, 2)
    )
    + ")",
    "GND": _power("GND"),
    "+3V3": _power("+3V3"),
    "PWR_FLAG": _power("PWR_FLAG", "power_out"),
}
_EFFECTS = "(effects (font (size 1.27 1.27)))"


class SheetBuilder:
    def __init__(self, uuid=ROOT, chain=None, extra=""):
        self.uuid = uuid
        self.chain = chain or f"/{ROOT}"
        self.used = set()
        self.body = [extra] if extra else []
        self.uuids = {}
        self._power = 0

    def add(self, text):
        self.body.append(text)
        return self

    def _new(self, name=None):
        value = str(uuid_module.uuid4())
        if name:
            self.uuids[name] = value
        return value

    def part(self, ref, kind, x, y, angle=0, mirror="", unit=1, value=None, footprint="", **fields):
        self.used.add(kind)
        lib = "power" if kind in ("GND", "+3V3", "PWR_FLAG") else "Demo"
        extra = "".join(
            f'(property "{k}" "{v}" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (hide yes)))\n'
            for k, v in {"Footprint": footprint, "Datasheet": "", **fields}.items()
        )
        chains = [self.chain] if isinstance(self.chain, str) else self.chain
        paths = " ".join(f'(path "{c}" (reference "{ref}") (unit {unit}))' for c in chains)
        return self.add(
            f'(symbol (lib_id "{lib}:{kind}") (at {x} {y} {angle})'
            + (f" (mirror {mirror})" if mirror else "")
            + f" (unit {unit}) (in_bom yes) (on_board yes) (dnp no)\n"
            f'(uuid "{self._new(ref if unit == 1 else f"{ref}:{unit}")}")\n'
            f'(property "Reference" "{ref}" (at {x + 2.54} {y - 2.54} 0) {_EFFECTS})\n'
            f'(property "Value" "{value or kind}" (at {x + 2.54} {y} 0) {_EFFECTS})\n{extra}'
            f'(instances (project "demo" {paths})))'
        )

    def power(self, kind, x, y, angle=0):
        self._power += 1
        start = {"PWR_FLAG": "#FLG0"}.get(kind, "#PWR0")
        return self.part(f"{start}{self.uuid[-1]}{self._power}", kind, x, y, angle)

    def wire(self, *xy):
        for (x1, y1), (x2, y2) in zip(zip(xy[::2], xy[1::2]), zip(xy[2::2], xy[3::2])):
            self.add(
                f"(wire (pts (xy {x1} {y1}) (xy {x2} {y2})) (stroke (width 0) (type default)) "
                f'(uuid "{self._new()}"))'
            )
        return self

    def junction(self, x, y):
        return self.add(
            f'(junction (at {x} {y}) (diameter 0) (color 0 0 0 0) (uuid "{self._new()}"))'
        )

    def no_connect(self, x, y):
        return self.add(f'(no_connect (at {x} {y}) (uuid "{self._new()}"))')

    def label(self, name, x, y, angle=0, kind="label", shape="bidirectional"):
        shaped = f"(shape {shape}) " if kind != "label" else ""
        return self.add(
            f'({kind} "{name}" {shaped}(at {x} {y} {angle}) {_EFFECTS} (uuid "{self._new()}"))'
        )

    def hier(self, name, x, y, angle=180, shape="bidirectional"):
        return self.label(name, x, y, angle, "hierarchical_label", shape)

    def text(self, words, x, y):
        return self.add(f'(text "{words}" (at {x} {y} 0) {_EFFECTS} (uuid "{self._new()}"))')

    def block(self, name, file, x, y, w, h, pins=(), uuid=None, page="2"):
        """*pins*: (name, type, x, y, angle)."""
        block = uuid or self._new(name)
        drawn = "".join(
            f'(pin "{n}" {t} (at {px} {py} {a}) {_EFFECTS} (uuid "{self._new()}"))\n'
            for n, t, px, py, a in pins
        )
        return self.add(
            f"(sheet (at {x} {y}) (size {w} {h}) (stroke (width 0.1524) (type solid)) "
            f'(fill (color 0 0 0 0.0)) (uuid "{block}")\n'
            f'(property "Sheetname" "{name}" (at {x} {y - 1.27} 0) {_EFFECTS})\n'
            f'(property "Sheetfile" "{file}" (at {x} {y + h + 1.27} 0) {_EFFECTS})\n{drawn}'
            f'(instances (project "demo" (path "{self.chain}" (page "{page}")))))'
        )

    @property
    def content(self):
        libs = "\n".join(DEFINITIONS[k] for k in sorted(self.used))
        body = "\n".join("\t" + b for b in self.body)
        return (
            '(kicad_sch\n\t(version 20260306)\n\t(generator "eeschema")\n'
            f'\t(generator_version "10.0")\n\t(uuid "{self.uuid}")\n\t(paper "A4")\n'
            f"\t(lib_symbols\n{libs}\n\t)\n{body}\n"
            '\t(sheet_instances\n\t\t(path "/"\n\t\t\t(page "1")\n\t\t)\n\t)\n)\n'
        )

    def write(self, path):
        path = Path(path)
        path.write_text(self.content, encoding="utf-8", newline="\n")
        return path


def project(tmp_path, builder, name="demo"):
    """The root sheet of a project in *tmp_path*."""
    (tmp_path / f"{name}.kicad_pro").write_text(json.dumps({"meta": {"version": 3}}))
    return builder.write(tmp_path / f"{name}.kicad_sch")


def netlist(path):
    from utils.kicad_cli import resolve_kicad_cli
    from utils.kicad_netlist import export_netlist

    found = export_netlist(resolve_kicad_cli(), str(path))
    assert found is not None, f"KiCad cannot read {path}"
    return found


def groups(path):
    """Pin groups with more than one pin, as sorted strings."""
    from utils.netlist_proof import pin_groups

    return sorted(sorted(f"{r}.{p}" for r, p in g) for g in pin_groups(netlist(path)) if len(g) > 1)
