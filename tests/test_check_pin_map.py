"""check_pin_map: every symbol pin has its pad, on the netlist KiCad 10 writes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import verification_handlers  # noqa: E402
from commands.quality_handlers import QualityHandlersMixin  # noqa: E402
from commands.verification_handlers import VerificationHandlersMixin  # noqa: E402


class Interface(QualityHandlersMixin, VerificationHandlersMixin):
    """The two mixins as KiCADInterface combines them."""


def netlist(**pins):
    nodes = "".join(
        f'(net (code "1") (name "N") (node (ref "{ref}") (pin "{pin}")))'
        for ref, numbers in pins.items()
        for pin in numbers
    )
    comps = "".join(f'(comp (ref "{ref}") (value "x") (footprint "L:F"))' for ref in pins)
    return f'(export (version "E") (components {comps}) (nets {nodes}))'


@pytest.fixture
def kicad10(monkeypatch):
    """kicad-cli 10: no ``python`` netlist, the S-expression one works."""

    def install(text):
        def run(args, timeout=300):
            if args[args.index("--format") + 1] != "kicadsexpr":
                return {"success": False, "returncode": 1, "stderr": "Invalid format\n"}
            Path(args[args.index("-o") + 1]).write_text(text, encoding="utf-8")
            return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}

        monkeypatch.setattr(verification_handlers, "_run_cli", run)
        monkeypatch.setattr(verification_handlers, "resolve_kicad_cli", lambda: "kicad-cli")

    return install


def board(tmp_path, **pads):
    footprints = ""
    for ref, numbers in pads.items():
        body = "".join(
            f'(pad "{n.rstrip("!")}" smd rect (at 0 0) (size 1 1) (layers "F.Cu")'
            + ("" if n.endswith("!") or not n else ' (net 1 "N")')
            + ")"
            for n in numbers
        )
        footprints += f'(footprint "L:F" (layer "F.Cu") (at 1 1) (property "Reference" "{ref}" (at 0 0)) {body})'
    path = tmp_path / "b.kicad_pcb"
    path.write_text(f'(kicad_pcb (version 20241229) (generator "t") {footprints})', "utf-8")
    return path


def check(board_path, sheet="s.kicad_sch"):
    params = {"boardPath": str(board_path)}
    if sheet:
        params["schematicPath"] = sheet
    return Interface()._handle_check_pin_map(params)


def test_matching_parts_are_ok_on_kicad_10(tmp_path, kicad10):
    kicad10(netlist(U1=["1", "2"], R1=["1", "2"]))
    # Two pads may carry one number, for example a cooling pad in two pieces.
    result = check(board(tmp_path, U1=["1", "2", "2"], R1=["1", "2"]))
    assert result["verdict"] == "ok", result
    assert result["coverage"]["netlist"] == "checked"
    assert result["pad_mismatches"] == [] and result["unconnected_pads"] == []


def test_pins_without_a_pad_and_pads_without_a_pin_are_named(tmp_path, kicad10):
    kicad10(netlist(U1=["1", "2", "3"], R9=["1"]))
    result = check(board(tmp_path, U1=["1", "2", "MP"]))
    assert result["verdict"] == "issues"
    assert result["pad_mismatches"] == [
        {"reference": "R9", "kind": "no_footprint_on_board"},
        {
            "reference": "U1",
            "kind": "pad_count_mismatch",
            "board_only": ["MP"],
            "netlist_only": ["3"],
        },
    ]


def test_pads_without_a_number_need_no_net(tmp_path, kicad10):
    kicad10(netlist(U1=["1"]))
    # H1 is a mounting hole; the second pad of U1 only widens the solder paste.
    result = check(board(tmp_path, U1=["1", ""], H1=[""]))
    assert result["unconnected_pads"] == []
    assert result["verdict"] == "ok"


def test_a_numbered_pad_without_a_net_is_reported(tmp_path):
    result = check(board(tmp_path, U1=["1", "2!"]), sheet=None)
    assert result["unconnected_pads"] == [{"reference": "U1", "pad": "2"}]


def test_a_failed_netlist_export_is_incomplete_and_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(verification_handlers, "resolve_kicad_cli", lambda: "kicad-cli")
    monkeypatch.setattr(
        verification_handlers,
        "_run_cli",
        lambda args, timeout=300: {"success": False, "stderr": "Failed to load schematic\n"},
    )
    result = check(board(tmp_path, U1=["1"]))
    assert result["verdict"] == "INCOMPLETE"
    assert "Failed to load schematic" in result["coverage"]["netlist"]
