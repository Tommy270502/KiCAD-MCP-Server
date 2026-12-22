"""list_no_connects, move_no_connect and delete_no_connect.

add_no_connect could place an X on a pin, but nothing could take it off again:
after a symbol was redrawn or a pin came into use, the mark stayed behind.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.schematic_no_connects import (  # noqa: E402
    delete_no_connect,
    list_no_connects,
    move_no_connect,
)

pytestmark = pytest.mark.unit

FIRST = "bbbbbbbb-0000-0000-0000-000000000001"
SECOND = "bbbbbbbb-0000-0000-0000-000000000002"


def mark(x, y, uid):
    return f'\t(no_connect\n\t\t(at {x} {y})\n\t\t(uuid "{uid}")\n\t)\n'


# U1 at (100, 100), turned by 90 degrees: pin 1 (library -5.08, 0) then ends at
# (100, 105.08) and pin 2 (library 5.08, 0) at (100, 94.92).
SHEET = f"""(kicad_sch
\t(version 20260306)
\t(generator "eeschema")
\t(generator_version "10.0")
\t(uuid "11111111-2222-3333-4444-555555555555")
\t(paper "A4")
\t(lib_symbols
\t\t(symbol "T:U"
\t\t\t(symbol "U_1_1"
\t\t\t\t(pin input line
\t\t\t\t\t(at -5.08 0 0)
\t\t\t\t\t(length 2.54)
\t\t\t\t\t(name "IN")
\t\t\t\t\t(number "1")
\t\t\t\t)
\t\t\t\t(pin output line
\t\t\t\t\t(at 5.08 0 180)
\t\t\t\t\t(length 2.54)
\t\t\t\t\t(name "OUT")
\t\t\t\t\t(number "2")
\t\t\t\t)
\t\t\t)
\t\t)
\t)
{mark(100, 105.08, FIRST)}{mark(137.16, 91.44, SECOND)}\t(symbol
\t\t(lib_id "T:U")
\t\t(at 100 100 90)
\t\t(unit 1)
\t\t(uuid "cccccccc-0000-0000-0000-000000000001")
\t\t(property "Reference" "U1"
\t\t\t(at 100 90 0)
\t\t)
\t\t(property "Value" "U"
\t\t\t(at 100 92 0)
\t\t)
\t)
\t(sheet_instances
\t\t(path "/"
\t\t\t(page "1")
\t\t)
\t)
)
"""


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    path = tmp_path / "s.kicad_sch"
    path.write_text(SHEET, encoding="utf-8", newline="\n")
    return path


def call(command, path, **params):
    return command({"schematicPath": str(path), **params})


def content(path):
    return path.read_bytes().decode("utf-8")


def test_list_names_the_pin_under_each_mark_and_flags_strays(sheet):
    result = call(list_no_connects, sheet)
    assert result["success"], result
    assert result["count"] == 2
    assert result["noConnects"][0] == {
        "uuid": FIRST,
        "position": {"x": 100.0, "y": 105.08},
        "pin": "U1/1",
    }
    assert result["noConnects"][1]["uuid"] == SECOND
    assert result["noConnects"][1]["pin"] is None
    assert "1 on no pin" in result["message"] and "to be deleted" in result["message"]
    assert f"(137.16, 91.44) uuid {SECOND}" in result["message"]


def test_a_mark_at_the_end_of_a_wire_from_a_pin_is_no_leftover(sheet):
    wire = "\t(wire\n\t\t(pts\n\t\t\t(xy 100 94.92) (xy 137.16 91.44)\n\t\t)\n\t)\n"
    sheet.write_text(SHEET.replace("\t(sheet_instances", wire + "\t(sheet_instances"))
    result = call(list_no_connects, sheet)
    assert result["noConnects"][1]["onWireTo"] == "U1.2 OUT"
    assert "on no pin" not in result["message"]


@pytest.mark.parametrize(
    "target",
    [
        {"uuid": FIRST},
        {"position": [100, 105.08]},
        {"position": {"x": 100, "y": 105.08}},
        {"componentRef": "U1", "pinNumber": "1"},
        {"componentRef": "U1", "pinNumber": 1},
    ],
)
def test_delete_by_uuid_position_or_pin(sheet, target):
    result = call(delete_no_connect, sheet, **target)
    assert result["success"], result
    assert content(sheet) == SHEET.replace(mark(100, 105.08, FIRST), "")
    assert result["deleted"]["uuid"] == FIRST


def test_move_to_a_pin_keeps_the_mark_and_its_uuid(sheet):
    result = call(move_no_connect, sheet, uuid=SECOND, toComponentRef="U1", toPinNumber="2")
    assert result["success"], result
    assert content(sheet) == SHEET.replace("(at 137.16 91.44)", "(at 100 94.92)")
    assert result["noConnect"] == {
        "uuid": SECOND,
        "position": {"x": 100.0, "y": 94.92},
        "pin": "U1/2",
    }


def test_move_to_a_position(sheet):
    assert call(move_no_connect, sheet, position=[137.16, 91.44], toPosition=[139.7, 91.44])[
        "success"
    ]
    assert content(sheet) == SHEET.replace("(at 137.16 91.44)", "(at 139.7 91.44)")


def test_move_onto_another_mark_is_refused(sheet):
    result = call(move_no_connect, sheet, uuid=SECOND, toPosition=[100, 105.08])
    assert not result["success"]
    assert FIRST in result["message"]
    assert content(sheet) == SHEET


def test_a_miss_lists_the_marks_on_the_sheet(sheet):
    result = call(delete_no_connect, sheet, position=[1, 2])
    assert not result["success"]
    assert "(100, 105.08)" in result["message"] and "(137.16, 91.44)" in result["message"]
    assert content(sheet) == SHEET


@pytest.mark.parametrize(
    "command, params, word",
    [
        (delete_no_connect, {}, "uuid"),
        (delete_no_connect, {"position": [1]}, "position"),
        (delete_no_connect, {"componentRef": "U1"}, "pinNumber"),
        (delete_no_connect, {"componentRef": "U9", "pinNumber": "1"}, "U9"),
        (move_no_connect, {"uuid": FIRST}, "toPosition"),
        (move_no_connect, {"uuid": FIRST, "toComponentRef": "U1", "toPinNumber": "7"}, "7"),
    ],
)
def test_bad_requests_are_refused_and_write_nothing(sheet, command, params, word):
    result = call(command, sheet, **params)
    assert not result["success"]
    assert word in result["message"]
    assert content(sheet) == SHEET


def test_an_empty_sheet_lists_nothing(tmp_path):
    path = tmp_path / "e.kicad_sch"
    path.write_text('(kicad_sch\n\t(uuid "x")\n\t(paper "A4")\n\t(lib_symbols)\n)\n')
    result = call(list_no_connects, path)
    assert result["success"] and result["noConnects"] == [] and result["count"] == 0
    assert result["message"].startswith("No no-connect marks")
