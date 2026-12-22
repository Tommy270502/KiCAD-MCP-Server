"""get_schematic_title_block and set_schematic_title_block."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands.schematic_title_block import (  # noqa: E402
    get_schematic_title_block,
    set_schematic_title_block,
)

pytestmark = pytest.mark.unit

HEAD = """(kicad_sch
\t(version 20260306)
\t(generator "eeschema")
\t(generator_version "10.0")
\t(uuid "11111111-2222-3333-4444-555555555555")
\t(paper "A4")
"""
TAIL = """\t(lib_symbols)
\t(sheet_instances
\t\t(path "/"
\t\t\t(page "1")
\t\t)
\t)
)
"""
BLOCK = """\t(title_block
\t\t(title "Power \\"A\\"")
\t\t(date "2026-12-22")
\t\t(rev "1")
\t\t(company "Example Company")
\t\t(comment 1 "first")
\t\t(comment 4 "fourth")
\t)
"""


def write(tmp_path, text) -> Path:
    path = tmp_path / "s.kicad_sch"
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def get(path):
    return get_schematic_title_block({"schematicPath": str(path)})


def put(path, **fields):
    return set_schematic_title_block({"schematicPath": str(path), **fields})


def content(path):
    return path.read_bytes().decode("utf-8")


def test_reads_every_field(tmp_path):
    result = get(write(tmp_path, HEAD + BLOCK + TAIL))
    assert result["success"]
    assert result["titleBlock"] == {
        "title": 'Power "A"',
        "date": "2026-12-22",
        "revision": "1",
        "company": "Example Company",
        "comments": {"1": "first", "4": "fourth"},
    }


def test_a_sheet_without_title_block_reads_empty(tmp_path):
    assert get(write(tmp_path, HEAD + TAIL))["titleBlock"] == {
        "title": "",
        "date": "",
        "revision": "",
        "company": "",
        "comments": {},
    }


def test_new_block_goes_after_the_paper_in_kicads_order(tmp_path):
    path = write(tmp_path, HEAD + TAIL)
    result = put(
        path, company="Example Company", revision="1", date="2026-12-22", title="Sensor board"
    )
    assert result["success"], result
    assert content(path) == (
        HEAD
        + '\t(title_block\n\t\t(title "Sensor board")\n\t\t(date "2026-12-22")\n\t\t(rev "1")\n'
        + '\t\t(company "Example Company")\n\t)\n'
        + TAIL
    )
    assert result["titleBlock"]["title"] == "Sensor board"


def test_only_the_given_fields_change(tmp_path):
    path = write(tmp_path, HEAD + BLOCK + TAIL)
    assert put(path, revision="2", comments={"4": "changed", "2": "second"})["success"]
    expected = (
        BLOCK.replace('(rev "1")', '(rev "2")')
        .replace('(comment 1 "first")\n', '(comment 1 "first")\n\t\t(comment 2 "second")\n')
        .replace("fourth", "changed")
    )
    assert content(path) == HEAD + expected + TAIL


def test_an_empty_string_clears_a_field_and_the_last_one_removes_the_block(tmp_path):
    path = write(tmp_path, HEAD + BLOCK + TAIL)
    assert put(path, title="", comments={"1": "", "4": ""})["success"]
    assert content(path) == (
        HEAD
        + '\t(title_block\n\t\t(date "2026-12-22")\n\t\t(rev "1")\n'
        + '\t\t(company "Example Company")\n\t)\n'
        + TAIL
    )
    assert put(path, date="", revision="", company="")["success"]
    assert content(path) == HEAD + TAIL


def test_quotes_and_line_endings_survive(tmp_path):
    path = tmp_path / "s.kicad_sch"
    path.write_bytes((HEAD + TAIL).replace("\n", "\r\n").encode())
    assert put(path, title='5" screen \\ rev')["success"]
    assert '(title "5\\" screen \\\\ rev")\r\n' in content(path)
    assert "\n" not in content(path).replace("\r\n", "")
    assert get(path)["titleBlock"]["title"] == '5" screen \\ rev'


@pytest.mark.parametrize(
    "fields, word",
    [
        ({}, "nothing to change"),
        ({"title": 5}, "title"),
        ({"comments": ["x"]}, "comments"),
        ({"comments": {"0": "x"}}, "1 to 9"),
        ({"comments": {"10": "x"}}, "1 to 9"),
        ({"comments": {"1": 5}}, "comments"),
    ],
)
def test_bad_values_are_refused_and_write_nothing(tmp_path, fields, word):
    path = write(tmp_path, HEAD + BLOCK + TAIL)
    result = put(path, **fields)
    assert not result["success"]
    assert word in result["message"]
    assert content(path) == HEAD + BLOCK + TAIL


def test_schematic_must_exist(tmp_path):
    assert "schematicPath" in get_schematic_title_block({})["message"]
    assert "not found" in put(tmp_path / "nope.kicad_sch", title="x")["message"]


def test_a_title_block_inside_a_string_is_not_the_title_block(tmp_path):
    note = '\t(text "(title_block (title \\"fake\\"))"\n\t\t(at 0 0 0)\n\t)\n'
    path = write(tmp_path, HEAD + TAIL.replace("\t(sheet_instances", note + "\t(sheet_instances"))
    assert get(path)["titleBlock"]["title"] == ""
    assert put(path, title="real")["success"]
    assert note in content(path)
