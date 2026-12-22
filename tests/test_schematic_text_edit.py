"""edit_schematic_text and delete_schematic_text: change or remove a note on a sheet.

list_schematic_texts and add_schematic_text existed without a way to correct a
note afterwards, so a design change left stale numbers on the sheet. An edit
rewrites only the fields asked for; every other byte of the file stays.
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.schematic_texts import (  # noqa: E402
    delete_schematic_text,
    edit_schematic_text,
)
from commands.wire_manager import WireManager  # noqa: E402

pytestmark = pytest.mark.unit

NOTE = "aaaaaaaa-0000-0000-0000-000000000001"
HEADING = "aaaaaaaa-0000-0000-0000-000000000002"
PLAIN = "aaaaaaaa-0000-0000-0000-000000000003"

# As eeschema 10 writes them: a note with a font face and thickness this module
# does not manage, a bold heading, and a centred text without (justify ...).
NOTE_BLOCK = f"""\t(text "C3: fit 3.9 pF\\nsay \\"when\\" (maybe)"
\t\t(exclude_from_sim no)
\t\t(at 78.74 132.08 0)
\t\t(effects
\t\t\t(font
\t\t\t\t(face "Some Font")
\t\t\t\t(size 1.524 1.524)
\t\t\t\t(thickness 0.2)
\t\t\t)
\t\t\t(justify left bottom)
\t\t)
\t\t(uuid "{NOTE}")
\t)
"""
HEADING_BLOCK = f"""\t(text "NFC tag"
\t\t(exclude_from_sim no)
\t\t(at 114.3 62.23 0)
\t\t(effects
\t\t\t(font
\t\t\t\t(size 1.27 1.27)
\t\t\t\t(bold yes)
\t\t\t)
\t\t\t(justify left bottom)
\t\t)
\t\t(uuid "{HEADING}")
\t)
"""
PLAIN_BLOCK = f"""\t(text "centred"
\t\t(exclude_from_sim no)
\t\t(at 50.8 50.8 90)
\t\t(effects
\t\t\t(font
\t\t\t\t(size 1.27 1.27)
\t\t\t)
\t\t)
\t\t(uuid "{PLAIN}")
\t)
"""
# The body of a library symbol holds texts too; they must stay out of reach.
SHEET = f"""(kicad_sch
\t(version 20260306)
\t(generator "eeschema")
\t(generator_version "10.0")
\t(uuid "11111111-2222-3333-4444-555555555555")
\t(paper "A4")
\t(lib_symbols
\t\t(symbol "T:X"
\t\t\t(symbol "X_0_1"
\t\t\t\t(text "in a symbol"
\t\t\t\t\t(at 0 0 0)
\t\t\t\t\t(effects
\t\t\t\t\t\t(font
\t\t\t\t\t\t\t(size 1.27 1.27)
\t\t\t\t\t\t)
\t\t\t\t\t)
\t\t\t\t)
\t\t\t)
\t\t)
\t)
{NOTE_BLOCK}{HEADING_BLOCK}{PLAIN_BLOCK}\t(sheet_instances
\t\t(path "/"
\t\t\t(page "1")
\t\t)
\t)
\t(embedded_fonts no)
)
"""


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    path = tmp_path / "s.kicad_sch"
    path.write_text(SHEET, encoding="utf-8", newline="\n")
    return path


def edit(path: Path, uuid: str, **changes):
    return edit_schematic_text({"schematicPath": str(path), "uuid": uuid, **changes})


def content(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def texts(path: Path) -> dict:
    return {t["uuid"]: t for t in WireManager.list_texts(path)}


# --- editing ------------------------------------------------------------------


def test_new_text_replaces_only_the_string(sheet):
    result = edit(sheet, NOTE, text='C3: fit 8.2 pF\nsay "now"')
    assert result["success"], result
    assert content(sheet) == SHEET.replace(
        'C3: fit 3.9 pF\\nsay \\"when\\" (maybe)', 'C3: fit 8.2 pF\\nsay \\"now\\"'
    )
    assert result["text"]["text"] == 'C3: fit 8.2 pF\nsay "now"'


def test_move_changes_only_the_position_and_keeps_the_angle(sheet):
    assert edit(sheet, PLAIN, position=[50.8, 63.5])["success"]
    assert content(sheet) == SHEET.replace("(at 50.8 50.8 90)", "(at 50.8 63.5 90)")


def test_position_also_takes_an_object(sheet):
    assert edit(sheet, NOTE, position={"x": 78.74, "y": 123.19})["success"]
    assert content(sheet) == SHEET.replace("(at 78.74 132.08 0)", "(at 78.74 123.19 0)")


def test_angle_alone_keeps_the_position(sheet):
    assert edit(sheet, NOTE, angle=90)["success"]
    assert content(sheet) == SHEET.replace("(at 78.74 132.08 0)", "(at 78.74 132.08 90)")


def test_font_size_leaves_face_and_thickness(sheet):
    assert edit(sheet, NOTE, fontSize=2)["success"]
    assert content(sheet) == SHEET.replace("(size 1.524 1.524)", "(size 2 2)")


def test_bold_is_written_as_kicad_does_and_removed_again(sheet):
    assert edit(sheet, PLAIN, bold=True, italic=True)["success"]
    assert texts(sheet)[PLAIN]["bold"] and texts(sheet)[PLAIN]["italic"]
    assert "\t\t\t\t(size 1.27 1.27)\n\t\t\t\t(bold yes)\n\t\t\t\t(italic yes)\n\t\t\t)" in content(
        sheet
    )
    assert edit(sheet, PLAIN, bold=False, italic=False)["success"]
    assert content(sheet) == SHEET


def test_bold_given_twice_is_not_written_twice(sheet):
    assert edit(sheet, HEADING, bold=True)["success"]
    assert content(sheet) == SHEET


def test_justify_changes_the_side_and_keeps_the_vertical_part(sheet):
    assert edit(sheet, NOTE, justify="right")["success"]
    note = NOTE_BLOCK.replace("(justify left bottom)", "(justify right bottom)")
    assert content(sheet) == SHEET.replace(NOTE_BLOCK, note)


def test_center_drops_the_side_because_kicad_has_no_center_token(sheet):
    assert edit(sheet, NOTE, justify="center")["success"]
    note = NOTE_BLOCK.replace("(justify left bottom)", "(justify bottom)")
    assert content(sheet) == SHEET.replace(NOTE_BLOCK, note)


def test_justify_is_added_where_the_text_had_none(sheet):
    assert edit(sheet, PLAIN, justify="left")["success"]
    plain = PLAIN_BLOCK.replace(
        "\t\t\t)\n\t\t)\n\t\t(uuid", "\t\t\t)\n\t\t\t(justify left)\n\t\t)\n\t\t(uuid"
    )
    assert content(sheet) == SHEET.replace(PLAIN_BLOCK, plain)
    assert edit(sheet, PLAIN, justify="center")["success"]
    assert content(sheet) == SHEET


def test_old_bare_bold_token_is_replaced_not_doubled(tmp_path):
    # KiCad 7 wrote (font (size 1.27 1.27) bold)
    path = tmp_path / "k7.kicad_sch"
    old = SHEET.replace(
        "\t\t\t\t(size 1.27 1.27)\n\t\t\t\t(bold yes)\n", "\t\t\t\t(size 1.27 1.27) bold\n"
    )
    path.write_text(old, encoding="utf-8", newline="\n")
    assert edit(path, HEADING, bold=False)["success"]
    heading = content(path).split('(text "NFC tag"')[1].split("(uuid")[0]
    assert "bold" not in heading


def test_several_fields_at_once(sheet):
    result = edit(sheet, HEADING, text="Tag", position=[10, 20], angle=90, fontSize=2.54)
    assert result["success"]
    entry = texts(sheet)[HEADING]
    assert entry["text"] == "Tag"
    assert entry["position"] == {"x": 10.0, "y": 20.0}
    assert entry["angle"] == 90.0
    assert entry["font_size"] == 2.54
    assert entry["bold"] is True


def test_crlf_files_stay_crlf(tmp_path):
    path = tmp_path / "crlf.kicad_sch"
    path.write_bytes(SHEET.replace("\n", "\r\n").encode())
    assert edit(path, NOTE, position=[1, 2])["success"]
    assert content(path) == SHEET.replace("(at 78.74 132.08 0)", "(at 1 2 0)").replace("\n", "\r\n")


# --- refusals -----------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, word",
    [
        ({}, "nothing to change"),
        ({"text": ""}, "text"),
        ({"text": 5}, "text"),
        ({"position": [1]}, "position"),
        ({"position": [1, float("nan")]}, "position"),
        ({"angle": 45}, "angle"),
        ({"fontSize": 0}, "fontSize"),
        ({"justify": "middle"}, "justify"),
        ({"bold": "yes"}, "bold"),
    ],
)
def test_bad_values_are_refused_and_write_nothing(sheet, changes, word):
    result = edit(sheet, NOTE, **changes)
    assert not result["success"]
    assert word in result["message"]
    assert content(sheet) == SHEET


def test_unknown_uuid_lists_the_texts_there(sheet):
    result = edit(sheet, "no-such-uuid", text="x")
    assert not result["success"]
    assert NOTE in result["message"] and "NFC tag" in result["message"]
    assert "in a symbol" not in result["message"]
    assert content(sheet) == SHEET


@pytest.mark.parametrize("command", [edit_schematic_text, delete_schematic_text])
def test_uuid_and_an_existing_schematic_are_required(sheet, command):
    assert "uuid" in command({"schematicPath": str(sheet), "text": "x"})["message"]
    assert "schematicPath" in command({"uuid": NOTE, "text": "x"})["message"]
    missing = command({"schematicPath": str(sheet) + ".nope", "uuid": NOTE, "text": "x"})
    assert "not found" in missing["message"]


# --- deleting -----------------------------------------------------------------


def test_delete_removes_only_that_text(sheet):
    result = delete_schematic_text({"schematicPath": str(sheet), "uuid": HEADING})
    assert result["success"], result
    assert content(sheet) == SHEET.replace(HEADING_BLOCK, "")
    assert result["deleted"]["text"] == "NFC tag"


def test_delete_unknown_uuid_changes_nothing(sheet):
    result = delete_schematic_text({"schematicPath": str(sheet), "uuid": "nope"})
    assert not result["success"]
    assert content(sheet) == SHEET


# --- KiCad itself -------------------------------------------------------------


def _cli() -> str:
    cli = shutil.which("kicad-cli")
    if not cli:
        pytest.skip("kicad-cli not installed")
    return cli


@pytest.mark.integration
@pytest.mark.parametrize("justify", ["left", "center", "right"])
def test_kicad_loads_edited_and_added_texts(sheet, tmp_path, justify):
    """KiCad's parser knows left, right, top, bottom and mirror, but not center."""
    assert edit(sheet, NOTE, justify=justify, bold=True)["success"]
    assert WireManager.add_text(sheet, "added", [20, 20], justify=justify)
    run = subprocess.run(
        [_cli(), "sch", "export", "svg", "-o", str(tmp_path / "out"), str(sheet)],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "added" in (tmp_path / "out" / "s.svg").read_text(encoding="utf-8")
