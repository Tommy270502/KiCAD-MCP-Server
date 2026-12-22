"""create_symbol can hide pin names or numbers and move the names.

Pin names that ran into the drawing were why two symbols had to be redrawn.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

pytestmark = pytest.mark.unit


def header(tmp_path, **params):
    from kicad_interface import KiCADInterface

    library = tmp_path / "x.kicad_sym"
    pin = {"name": "LA", "number": "1", "type": "passive", "at": {"x": 0, "y": 0, "angle": 0}}
    result = KiCADInterface().handle_command(
        "create_symbol", {"libraryPath": str(library), "name": "ANT", "pins": [pin], **params}
    )
    assert result["success"] is True, result
    text = library.read_text(encoding="utf-8")
    return text[text.index('(symbol "ANT"') : text.index("(property")].split("\n")[1:-1]


REST = ["    (exclude_from_sim no)", "    (in_bom yes)", "    (on_board yes)"]


def test_nothing_is_written_unless_asked(tmp_path):
    assert header(tmp_path) == REST


@pytest.mark.parametrize(
    "params, lines",
    [
        ({"hidePinNames": True}, ["    (pin_names (hide yes))"]),
        ({"pinNameOffset": 0.254}, ["    (pin_names (offset 0.254))"]),
        ({"pinNameOffset": 0, "hidePinNames": True}, ["    (pin_names (offset 0) (hide yes))"]),
        ({"hidePinNumbers": True}, ["    (pin_numbers (hide yes))"]),
        (
            {"hidePinNumbers": True, "hidePinNames": True},
            ["    (pin_numbers (hide yes))", "    (pin_names (hide yes))"],
        ),
        ({"hidePinNames": False, "hidePinNumbers": False}, []),
    ],
)
def test_the_setting_is_written_as_kicad_does(tmp_path, params, lines):
    assert header(tmp_path, **params) == lines + REST
