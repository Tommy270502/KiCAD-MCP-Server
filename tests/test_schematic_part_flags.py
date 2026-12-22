"""edit_schematic_component sets a part's five KiCad flags; get_schematic_component reads them.

Do not populate, in BOM, on board, in position files, exclude from simulation:
until now the only way to leave a part out was to type "DNP" as its value.
"""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit

ALL_FLAGS = "(exclude_from_sim no) (in_bom yes) (on_board yes) (in_pos_files yes) (dnp no)"


def placed(ref, flags=ALL_FLAGS, unit=1, uuid="aaaaaaaa-0000-0000-0000-000000000001"):
    lines = "".join(f"\t\t{flag}\n" for flag in re.findall(r"\(\w+ \w+\)", flags))
    return (
        f'\t(symbol\n\t\t(lib_id "Device:R")\n\t\t(at 50 50 0)\n\t\t(unit {unit})\n{lines}'
        f'\t\t(uuid "{uuid}")\n'
        f'\t\t(property "Reference" "{ref}"\n\t\t\t(at 52 48 0)\n\t\t)\n'
        f'\t\t(property "Value" "10k"\n\t\t\t(at 52 52 0)\n\t\t)\n\t)\n'
    )


def sheet(tmp_path, *symbols, version=20260306):
    f = tmp_path / "s.kicad_sch"
    f.write_text(
        f'(kicad_sch\n\t(version {version})\n\t(generator "eeschema")\n\t(paper "A4")\n'
        + '\t(lib_symbols\n\t\t(symbol "Device:R"\n\t\t\t(in_bom yes)\n\t\t\t(on_board yes)\n\t\t)\n\t)\n'
        + "".join(symbols)
        + ")\n",
        encoding="utf-8",
    )
    return f


def call(command, path, **params):
    from kicad_interface import KiCADInterface

    return KiCADInterface().handle_command(command, {"schematicPath": str(path), **params})


def flags_of(path, reference="R1"):
    return call("get_schematic_component", path, reference=reference)["flags"]


@pytest.mark.parametrize(
    "param, value, before, after",
    [
        ("dnp", True, "(dnp no)", "(dnp yes)"),
        ("inBom", False, "(in_bom yes)", "(in_bom no)"),
        ("onBoard", False, "(on_board yes)", "(on_board no)"),
        ("inPosFiles", False, "(in_pos_files yes)", "(in_pos_files no)"),
        ("excludeFromSim", True, "(exclude_from_sim no)", "(exclude_from_sim yes)"),
    ],
)
def test_a_flag_changes_only_its_own_line(tmp_path, param, value, before, after):
    f = sheet(tmp_path, placed("R1"))
    head, body = f.read_text(encoding="utf-8").split("(lib_id", 1)
    result = call("edit_schematic_component", f, reference="R1", **{param: value})
    assert result["success"] is True, result
    assert result["updated"] == {"flags": {param: value}}
    assert f.read_text(encoding="utf-8") == head + "(lib_id" + body.replace(before, after)


def test_the_flags_are_read_back(tmp_path):
    f = sheet(tmp_path, placed("R1"))
    assert flags_of(f) == {
        "dnp": False,
        "inBom": True,
        "onBoard": True,
        "inPosFiles": True,
        "excludeFromSim": False,
    }
    call("edit_schematic_component", f, reference="R1", dnp=True, inPosFiles=False)
    assert flags_of(f) == {
        "dnp": True,
        "inBom": True,
        "onBoard": True,
        "inPosFiles": False,
        "excludeFromSim": False,
    }


def test_a_flag_the_file_leaves_out_is_added_in_kicads_order(tmp_path):
    f = sheet(tmp_path, placed("R1", "(in_bom yes) (on_board yes)"))
    call("edit_schematic_component", f, reference="R1", dnp=True, excludeFromSim=True)
    assert (
        "\t\t(unit 1)\n\t\t(exclude_from_sim yes)\n\t\t(in_bom yes)\n\t\t(on_board yes)\n"
        "\t\t(dnp yes)\n\t\t(uuid" in f.read_text(encoding="utf-8")
    )


def test_a_part_without_any_flag_gets_one(tmp_path):
    f = sheet(tmp_path, placed("R1", ""))
    call("edit_schematic_component", f, reference="R1", dnp=True)
    assert "\t\t(unit 1)\n\t\t(dnp yes)\n\t\t(uuid" in f.read_text(encoding="utf-8")


def test_every_unit_of_a_part_gets_the_flag_and_no_other_part(tmp_path):
    f = sheet(
        tmp_path,
        placed("U1", unit=1),
        placed("U10", uuid="aaaaaaaa-0000-0000-0000-000000000002"),
        placed("U1", unit=2, uuid="aaaaaaaa-0000-0000-0000-000000000003"),
    )
    call("edit_schematic_component", f, reference="U1", dnp=True)
    text = f.read_text(encoding="utf-8")
    assert [b.count("(dnp yes)") for b in text.split("\t(symbol\n")[1:]] == [1, 0, 1]


def test_flags_go_with_a_rename_and_a_new_value(tmp_path):
    f = sheet(tmp_path, placed("R1"))
    result = call(
        "edit_schematic_component", f, reference="R1", newReference="R7", value="22k", dnp=True
    )
    assert result["updated"] == {"value": "22k", "reference": "R7", "flags": {"dnp": True}}
    assert flags_of(f, "R7")["dnp"] is True


def test_position_files_need_a_kicad_10_sheet(tmp_path):
    old = "(exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no)"
    f = sheet(tmp_path, placed("R1", old), version=20250114)
    before = f.read_bytes()
    result = call("edit_schematic_component", f, reference="R1", inPosFiles=False)
    assert result["success"] is False
    assert "KiCad 10" in result["message"] and "inPosFiles" in result["message"]
    assert f.read_bytes() == before
    assert "inPosFiles" not in flags_of(f)
    assert call("edit_schematic_component", f, reference="R1", dnp=True)["success"] is True


@pytest.mark.parametrize("bad", ["yes", 1, None])
def test_a_flag_is_true_or_false(tmp_path, bad):
    f = sheet(tmp_path, placed("R1"))
    before = f.read_bytes()
    result = call("edit_schematic_component", f, reference="R1", value="22k", dnp=bad)
    if bad is None:  # left out
        assert result["updated"] == {"value": "22k"}
        return
    assert result["success"] is False and "dnp" in result["message"]
    assert f.read_bytes() == before


def test_text_that_looks_like_a_flag_is_left_alone(tmp_path):
    note = '\t\t(property "Note" "set (dnp no) here"\n\t\t\t(at 0 0 0)\n\t\t)\n\t\t(uuid'
    f = sheet(tmp_path, placed("R1").replace("\t\t(uuid", note, 1))
    call("edit_schematic_component", f, reference="R1", dnp=True)
    text = f.read_text(encoding="utf-8")
    assert '"set (dnp no) here"' in text and text.count("(dnp yes)") == 1


@pytest.mark.skipif(not shutil.which("kicad-cli"), reason="needs kicad-cli")
def test_kicad_reads_the_flags(tmp_path):
    f = sheet(tmp_path, placed("R1"))
    result = call(
        "edit_schematic_component", f, reference="R1", dnp=True, inBom=False, inPosFiles=False
    )
    assert result["success"] is True, result
    out = tmp_path / "n.net"
    subprocess.run(
        ["kicad-cli", "sch", "export", "netlist", "-o", str(out), str(f)],
        check=True,
        capture_output=True,
    )
    from utils.kicad_netlist import parse_netlist

    part = parse_netlist(out.read_text(encoding="utf-8")).components[0]
    assert part["dnp"] and part["exclude_from_bom"] and part["exclude_from_pos_files"]
    assert not part["exclude_from_board"]
