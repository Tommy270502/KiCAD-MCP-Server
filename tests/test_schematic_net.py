"""Tests for commands/schematic_net.py and schematic_net_handlers.py.

Fixtures are hand-written minimal .kicad_sch S-expressions in tmp_path; no
pcbnew / KiCad is involved.  Covers add_bus, add_bus_entry, delete_bus,
list_buses, add_junction, rename_schematic_net, byte-preservation of other
file content and the open-schematic guard convention.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
import sexpdata

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import schematic_net as sn  # noqa: E402
from commands.schematic_net_handlers import SchematicNetHandlersMixin  # noqa: E402

import kicad_interface  # noqa: E402
from kicad_interface import KiCADInterface, KiCADProcessManager  # noqa: E402

from commands.quality import parse_sexp, top_level  # noqa: E402

HEADER = (
    '(kicad_sch (version 20241211) (generator "test")\n'
    '  (uuid "aaaaaaaa-0000-0000-0000-000000000000")\n'
    '  (paper "A4")\n'
)
FOOTER = '  (sheet_instances (path "/" (page "1")))\n)\n'


def _sch_text(body: str = "") -> str:
    return HEADER + body + FOOTER


def _write_sch(tmp_path: Path, body: str = "", name: str = "test.kicad_sch") -> Path:
    path = tmp_path / name
    path.write_text(_sch_text(body), encoding="utf-8")
    return path


def _bus(x1: float, y1: float, x2: float, y2: float, n: int) -> str:
    return (
        f"  (bus (pts (xy {x1} {y1}) (xy {x2} {y2}))\n"
        f"    (stroke (width 0) (type default))\n"
        f'    (uuid "10000000-0000-0000-0000-{n:012d}"))\n'
    )


def _label(kind: str, name: str, x: float, y: float, n: int) -> str:
    shape = " (shape input)" if kind != "label" else ""
    return (
        f'  ({kind} "{name}"{shape} (at {x} {y} 0)\n'
        f"    (effects (font (size 1.27 1.27)) (justify left bottom))\n"
        f'    (uuid "c0000000-0000-0000-0000-{n:012d}"))\n'
    )


# ---------------------------------------------------------------------------
# add_bus
# ---------------------------------------------------------------------------


def test_add_bus_success_preserves_rest_of_file(tmp_path):
    path = _write_sch(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = sn.add_bus(
        path,
        [{"x": 0, "y": 0}, {"x": 10.16, "y": 0}, [10.16, 5.08]],
    )

    assert result["success"] is True
    assert result["count"] == 2
    assert len(result["segments"]) == 2
    assert result["segments"][0]["start"] == {"x": 0.0, "y": 0.0}
    assert result["segments"][0]["end"] == {"x": 10.16, "y": 0.0}
    assert result["segments"][1]["start"] == {"x": 10.16, "y": 0.0}
    assert result["segments"][1]["end"] == {"x": 10.16, "y": 5.08}
    assert result["segments"][0]["uuid"] != result["segments"][1]["uuid"]

    text = path.read_text(encoding="utf-8")
    assert text.count("(bus (pts (xy ") == 2
    assert "(stroke (width 0) (type default))" in text
    assert '(uuid "' in text
    close_idx = original.rfind(")")
    assert text.startswith(original[:close_idx])
    assert text.endswith(original[close_idx:])
    root = parse_sexp(path)
    assert len(top_level(root, "bus")) == 2
    assert "connectivity/ERC not verified" in result["coverage"]["note"]


def test_add_bus_snaps_to_grid_by_default_and_can_disable_snap(tmp_path):
    path = _write_sch(tmp_path)

    snapped = sn.add_bus(path, [[0.4, 0.3], [10.2, 0.0]])
    assert snapped["success"] is True
    assert snapped["segments"][0] == {
        "start": {"x": 0.0, "y": 0.0},
        "end": {"x": 10.16, "y": 0.0},
        "uuid": snapped["segments"][0]["uuid"],
    }
    assert "(xy 0 0) (xy 10.16 0)" in path.read_text(encoding="utf-8")

    path2 = _write_sch(tmp_path, name="unsnapped.kicad_sch")
    raw = sn.add_bus(path2, [[0.4, 0.3], [10.2, 0.0]], snap=False)
    assert raw["success"] is True
    assert raw["segments"][0]["start"] == {"x": 0.4, "y": 0.3}
    assert raw["segments"][0]["end"] == {"x": 10.2, "y": 0.0}
    assert "(xy 0.4 0.3) (xy 10.2 0)" in path2.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "points, grid_mm, expected",
    [
        ([[0, 0]], 1.27, "at least 2 points"),
        ([[0, 0], [0.1, 0.1], [10.16, 0]], 1.27, "identical"),
        ([[0, 0], [10.16, "bad"]], 1.27, "finite numbers"),
        ([[0, 0], [10.16, 0]], 0, "gridMm"),
    ],
)
def test_add_bus_rejects_invalid_input_without_writing(tmp_path, points, grid_mm, expected):
    path = _write_sch(tmp_path)
    before = path.read_bytes()

    result = sn.add_bus(path, points, grid_mm=grid_mm)

    assert result["success"] is False
    assert expected in result["message"]
    assert path.read_bytes() == before


def test_add_bus_rejects_missing_schematic(tmp_path):
    result = sn.add_bus(tmp_path / "missing.kicad_sch", [[0, 0], [1.27, 0]])
    assert result["success"] is False
    assert "not found" in result["message"]


# ---------------------------------------------------------------------------
# add_bus_entry
# ---------------------------------------------------------------------------


def test_add_bus_entry_success_and_defaults(tmp_path):
    path = _write_sch(tmp_path)
    original = path.read_text(encoding="utf-8")

    result = sn.add_bus_entry(path, 5.1, 2.5, size_x=2.54, size_y=-2.54)

    assert result["success"] is True
    placement = result["placement"]
    assert placement["at"] == {"x": 5.08, "y": 2.54}
    assert placement["size"] == {"x": 2.54, "y": -2.54}
    assert placement["uuid"]
    text = path.read_text(encoding="utf-8")
    assert "(bus_entry (at 5.08 2.54) (size 2.54 -2.54)" in text
    assert '(stroke (width 0) (type default)) (uuid "' in text
    close_idx = original.rfind(")")
    assert text.startswith(original[:close_idx])
    assert text.endswith(original[close_idx:])
    assert len(top_level(parse_sexp(path), "bus_entry")) == 1

    path2 = _write_sch(tmp_path, name="size_defaults.kicad_sch")
    defaults = sn.add_bus_entry(path2, 0, 0, snap=False)
    assert defaults["success"] is True
    assert defaults["placement"]["at"] == {"x": 0.0, "y": 0.0}
    assert defaults["placement"]["size"] == {"x": 2.54, "y": 2.54}


@pytest.mark.parametrize("size_x, size_y", [(0, 2.54), (2.54, 0)])
def test_add_bus_entry_rejects_zero_size(tmp_path, size_x, size_y):
    path = _write_sch(tmp_path)
    before = path.read_bytes()

    result = sn.add_bus_entry(path, 5.08, 2.54, size_x=size_x, size_y=size_y)

    assert result["success"] is False
    assert "non-zero" in result["message"]
    assert path.read_bytes() == before


def test_add_bus_entry_rejects_non_finite_coordinates(tmp_path):
    path = _write_sch(tmp_path)
    before = path.read_bytes()

    result = sn.add_bus_entry(path, float("inf"), 2.54)

    assert result["success"] is False
    assert "finite" in result["message"]
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# delete_bus
# ---------------------------------------------------------------------------


def test_delete_bus_success_reversed_endpoints_preserves_other_bus(tmp_path):
    body = _bus(0, 0, 10.16, 0, 1) + _bus(20.32, 0, 20.32, 5.08, 2)
    path = _write_sch(tmp_path, body)

    result = sn.delete_bus(
        path,
        {"x": 10.16, "y": 0},
        {"x": 0, "y": 0},
    )

    assert result["success"] is True
    assert result["deleted"] == {
        "start": {"x": 0.0, "y": 0.0},
        "end": {"x": 10.16, "y": 0.0},
    }
    assert result["count"] == 1
    assert path.read_text(encoding="utf-8") == _sch_text(_bus(20.32, 0, 20.32, 5.08, 2))


def test_delete_bus_matches_within_tolerance(tmp_path):
    path = _write_sch(tmp_path, _bus(439.42, 100.33, 449.58, 100.33, 1))

    result = sn.delete_bus(
        path,
        {"x": 439.41999999999996, "y": 100.33},
        {"x": 449.58, "y": 100.33},
        tolerance_mm=0.5,
    )

    assert result["success"] is True
    assert b"(bus" not in path.read_bytes()


def test_delete_bus_miss_lists_candidate_segments(tmp_path):
    body = _bus(0, 0, 10.16, 0, 1) + _bus(10.16, 0, 20.32, 0, 2)
    path = _write_sch(tmp_path, body)
    before = path.read_bytes()

    result = sn.delete_bus(
        path,
        {"x": 0, "y": 0},
        {"x": 20.32, "y": 0},
    )

    assert result["success"] is False
    assert path.read_bytes() == before
    assert result["busesAtStart"] == [
        {"start": {"x": 0.0, "y": 0.0}, "end": {"x": 10.16, "y": 0.0}, "at": "start"}
    ]
    assert result["busesAtEnd"] == [
        {"start": {"x": 10.16, "y": 0.0}, "end": {"x": 20.32, "y": 0.0}, "at": "end"}
    ]
    message = result["message"]
    assert "one bus segment" in message and "0.5 mm" in message
    assert "(0, 0) -> (10.16, 0)" in message
    assert "(10.16, 0) -> (20.32, 0)" in message


def test_delete_bus_miss_reports_segment_passing_through_point(tmp_path):
    path = _write_sch(tmp_path, _bus(0, 0, 20.32, 0, 1))

    result = sn.delete_bus(
        path,
        {"x": 10.16, "y": 0},
        {"x": 10.16, "y": 10.16},
    )

    assert result["success"] is False
    assert result["busesAtStart"] == [
        {"start": {"x": 0.0, "y": 0.0}, "end": {"x": 20.32, "y": 0.0}, "at": "middle"}
    ]
    assert result["busesAtEnd"] == []
    assert "(passes through)" in result["message"]
    assert "No bus touches end (10.16, 10.16)." in result["message"]


def test_delete_bus_rejects_bad_tolerance_and_missing_start(tmp_path):
    path = _write_sch(tmp_path)
    before = path.read_bytes()

    assert sn.delete_bus(path, {"x": 0, "y": 0}, {"x": 1, "y": 0}, tolerance_mm=0)[
        "success"
    ] is False
    assert sn.delete_bus(path, None, {"x": 1, "y": 0})["success"] is False
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# list_buses
# ---------------------------------------------------------------------------


def test_list_buses_reports_buses_entries_aliases_and_vector_labels(tmp_path):
    body = (
        _bus(0, 0, 10.16, 0, 1)
        + _bus(10.16, 0, 10.16, 5.08, 2)
        + "  (bus_entry (at 5.08 0) (size 2.54 2.54)\n"
        + "    (stroke (width 0) (type default))\n"
        + '    (uuid "22222222-0000-0000-0000-000000000001"))\n'
        + '  (bus_alias "MEM" (members "A0" "A1" "D[0..7]"))\n'
        + _label("label", "DATA[0..7]", 1, 2, 1)
        + _label("global_label", "ADDR[0..3]", 3, 4, 2)
        + _label("hierarchical_label", "PLAIN", 5, 6, 3)
        + _label("label", "PLAIN", 7, 8, 4)
    )
    path = _write_sch(tmp_path, body)

    result = sn.list_buses(path)

    assert result["success"] is True
    assert [b["lengthMm"] for b in result["buses"]] == [10.16, 5.08]
    assert result["buses"][0]["start"] == {"x": 0.0, "y": 0.0}
    assert result["buses"][1]["end"] == {"x": 10.16, "y": 5.08}
    assert result["bus_entries"] == [
        {"at": {"x": 5.08, "y": 0.0}, "size": {"x": 2.54, "y": 2.54}}
    ]
    assert result["bus_aliases"] == [
        {"name": "MEM", "members": ["A0", "A1", "D[0..7]"]}
    ]
    assert result["candidate_bus_labels"] == [
        {"kind": "label", "name": "DATA[0..7]", "at": {"x": 1.0, "y": 2.0}},
        {
            "kind": "global_label",
            "name": "ADDR[0..3]",
            "at": {"x": 3.0, "y": 4.0},
        },
    ]
    note = result["coverage"]["note"]
    assert "File-level parse only" in note
    assert "connectivity/ERC not verified" in note


def test_list_buses_missing_schematic(tmp_path):
    result = sn.list_buses(tmp_path / "nope.kicad_sch")
    assert result["success"] is False
    assert "not found" in result["message"]


# ---------------------------------------------------------------------------
# add_junction
# ---------------------------------------------------------------------------


def test_add_junction_success_and_duplicate_refusal(tmp_path):
    path = _write_sch(tmp_path)

    first = sn.add_junction(path, 10.16, 5.08)

    assert first["success"] is True
    assert first["junction"]["x"] == 10.16
    assert first["junction"]["y"] == 5.08
    assert first["count"] == 1
    text = path.read_text(encoding="utf-8")
    assert (
        '(junction (at 10.16 5.08) (diameter 0) (color 0 0 0 0) (uuid "' in text
    )
    assert len(top_level(parse_sexp(path), "junction")) == 1
    before = path.read_bytes()

    same = sn.add_junction(path, 10.16, 5.08)
    assert same["success"] is False
    assert "already exists" in same["message"]
    assert "0.01 mm" in same["message"]
    assert path.read_bytes() == before

    near = sn.add_junction(path, 10.165, 5.08)
    assert near["success"] is False
    assert "already exists" in near["message"]
    assert path.read_bytes() == before

    far = sn.add_junction(path, 10.18, 5.08)
    assert far["success"] is True
    assert far["count"] == 2
    assert len(top_level(parse_sexp(path), "junction")) == 2


def test_add_junction_rejects_non_finite_coordinates(tmp_path):
    path = _write_sch(tmp_path)
    before = path.read_bytes()

    result = sn.add_junction(path, float("nan"), 1.0)

    assert result["success"] is False
    assert "finite" in result["message"]
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# rename_schematic_net
# ---------------------------------------------------------------------------


RENAME_BODY = (
    _label("label", "OLD", 10, 10, 1)
    + _label("label", "OLD", 20, 20, 2)
    + _label("global_label", "OLD", 30, 30, 3)
    + _label("hierarchical_label", "OLD", 40, 40, 4)
    + _label("label", "KEEP", 50, 50, 5)
    + '  (symbol (lib_id "Device:R") (at 60 60 0)\n'
    + '    (property "Reference" "R1" (at 60 60 0))\n'
    + '    (property "Value" "OLD" (at 60 60 0))\n'
    + '    (pin "OLD" (at 60 60 0) (length 1.27)\n'
    + '      (name "OLD" (effects (font (size 1.27 1.27))))\n'
    + '      (number "1" (effects (font (size 1.27 1.27)))))\n'
    + "  )\n"
    + "  (sheet (at 80 80) (size 20 20)\n"
    + "    (stroke (width 0) (type default))\n"
    + "    (fill (color 0 0 0 0.0000))\n"
    + '    (uuid "44444444-0000-0000-0000-000000000001")\n'
    + '    (property "Sheetname" "S1" (at 80 79 0))\n'
    + '    (pin "OLD" input (at 80 80 0)\n'
    + "      (effects (font (size 1.27 1.27)) (justify right))\n"
    + '      (uuid "44444444-0000-0000-0000-000000000002"))\n'
    + "  )\n"
)


def test_rename_schematic_net_renames_all_label_types_and_preserves_rest(tmp_path):
    path = _write_sch(tmp_path, RENAME_BODY)
    original = path.read_text(encoding="utf-8")

    result = sn.rename_schematic_net(path, "OLD", "NEW")

    assert result["success"] is True
    assert result["counts"] == {
        "label": 2,
        "global_label": 1,
        "hierarchical_label": 1,
    }
    assert result["total"] == 4
    assert result["written"] is True
    assert result["changedPositions"] == [
        {"type": "label", "at": {"x": 10.0, "y": 10.0}},
        {"type": "label", "at": {"x": 20.0, "y": 20.0}},
        {"type": "global_label", "at": {"x": 30.0, "y": 30.0}},
        {"type": "hierarchical_label", "at": {"x": 40.0, "y": 40.0}},
    ]
    expected = (
        original.replace('(label "OLD"', '(label "NEW"')
        .replace('(global_label "OLD"', '(global_label "NEW"')
        .replace('(hierarchical_label "OLD"', '(hierarchical_label "NEW"')
    )
    text = path.read_text(encoding="utf-8")
    assert text == expected
    assert '(label "KEEP"' in text
    assert '(property "Value" "OLD"' in text
    assert '(pin "OLD"' in text
    assert '(name "OLD"' in text
    assert "(pin \"OLD\" input" in text
    assert "pin names" in result["coverage"]["note"]
    assert "sheet pins" in result["coverage"]["note"]
    assert sexpdata.loads(text)


def test_rename_schematic_net_filters_label_types(tmp_path):
    path = _write_sch(tmp_path, RENAME_BODY)

    result = sn.rename_schematic_net(path, "OLD", "NEW", label_types=["label"])

    assert result["success"] is True
    assert result["counts"] == {
        "label": 2,
        "global_label": 0,
        "hierarchical_label": 0,
    }
    assert result["total"] == 2
    text = path.read_text(encoding="utf-8")
    assert text.count('(label "NEW"') == 2
    assert '(global_label "OLD"' in text
    assert '(hierarchical_label "OLD"' in text


def test_rename_schematic_net_dry_run_does_not_write(tmp_path):
    path = _write_sch(tmp_path, RENAME_BODY)
    before = path.read_bytes()

    result = sn.rename_schematic_net(path, "OLD", "NEW", dry_run=True)

    assert result["success"] is True
    assert result["dryRun"] is True
    assert result["written"] is False
    assert result["counts"] == {
        "label": 2,
        "global_label": 1,
        "hierarchical_label": 1,
    }
    assert len(result["changedPositions"]) == 4
    assert "Dry run" in result["message"]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "old_name, new_name, label_types, expected",
    [
        ("OLD", "OLD", None, "identical"),
        ("", "NEW", None, "non-empty"),
        ("OLD", "", None, "non-empty"),
        ("OLD", "   ", None, "blank"),
        ("OLD", 'A"B', None, "quotes or newlines"),
        ("OLD", "A\nB", None, "quotes or newlines"),
        ("OLD", "NEW", ["label", "bogus"], "Invalid label type"),
        ("OLD", "NEW", [], "at least one"),
        ("OLD", "NEW", "label", "array"),
    ],
)
def test_rename_schematic_net_rejects_invalid_names_and_types(
    tmp_path, old_name, new_name, label_types, expected
):
    path = _write_sch(tmp_path, RENAME_BODY)
    before = path.read_bytes()

    result = sn.rename_schematic_net(
        path, old_name, new_name, label_types=label_types
    )

    assert result["success"] is False
    assert expected in result["message"]
    assert path.read_bytes() == before


def test_rename_schematic_net_no_match_is_noop(tmp_path):
    path = _write_sch(tmp_path, RENAME_BODY)
    before = path.read_bytes()

    result = sn.rename_schematic_net(path, "ABSENT", "NEW")

    assert result["success"] is True
    assert result["total"] == 0
    assert result["written"] is False
    assert "No matching labels" in result["message"]
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# Handler parameter wiring
# ---------------------------------------------------------------------------


def test_handlers_wire_parameters_and_require_path(tmp_path):
    path = _write_sch(tmp_path)
    handlers = SchematicNetHandlersMixin()

    added = handlers._handle_add_bus(
        {
            "schematicPath": str(path),
            "points": [[0.4, 0.3], [10.2, 0]],
            "gridMm": 1.27,
        }
    )
    assert added["success"] is True
    assert added["segments"][0]["start"] == {"x": 0.0, "y": 0.0}

    entry = handlers._handle_add_bus_entry(
        {"schematicPath": str(path), "x": 5.08, "y": 2.54}
    )
    assert entry["success"] is True
    assert entry["placement"]["size"] == {"x": 2.54, "y": 2.54}

    listed = handlers._handle_list_buses({"schematicPath": str(path)})
    assert listed["success"] is True
    assert len(listed["buses"]) == 1

    junction = handlers._handle_add_junction(
        {"schematicPath": str(path), "x": 2.54, "y": 2.54}
    )
    assert junction["success"] is True

    renamed = handlers._handle_rename_schematic_net(
        {
            "schematicPath": str(path),
            "oldName": "ABSENT",
            "newName": "NEW",
            "dryRun": True,
        }
    )
    assert renamed["success"] is True
    assert renamed["dryRun"] is True
    assert renamed["total"] == 0

    deleted = handlers._handle_delete_bus(
        {
            "schematicPath": str(path),
            "start": {"x": 0, "y": 0},
            "end": {"x": 10.16, "y": 0},
        }
    )
    assert deleted["success"] is True

    for handler in (
        handlers._handle_add_bus,
        handlers._handle_add_bus_entry,
        handlers._handle_delete_bus,
        handlers._handle_list_buses,
        handlers._handle_add_junction,
        handlers._handle_rename_schematic_net,
    ):
        missing = handler({})
        assert missing["success"] is False
        assert "schematicPath is required" in missing["message"]


# ---------------------------------------------------------------------------
# Open-schematic guard (mirrors tests/test_schematic_open_guard.py)
# ---------------------------------------------------------------------------


class _FakeIPCBackend:
    def __init__(self, open_schematics=(), connected=True):
        self.open_schematics = list(open_schematics)
        self.connected = connected

    def connect(self):
        self.connected = True
        return True

    def is_connected(self):
        return self.connected

    def get_open_schematics(self):
        return list(self.open_schematics)


def _make_iface(ipc_backend, calls):
    iface = KiCADInterface.__new__(KiCADInterface)
    iface.use_ipc = False
    iface.ipc_backend = ipc_backend
    iface.ipc_board_api = None
    iface.board = None
    iface.session_backend = None
    iface.session_board_path = None
    iface._last_auto_save_status = None

    def handler(params):
        calls.append(params)
        return {"success": True}

    iface.command_routes = {
        name: handler
        for name in KiCADInterface._SCHEMATIC_MUTATING_COMMANDS | {"list_buses"}
    }
    return iface


def _run_guarded(open_schematics, command, params):
    calls: List[Dict[str, Any]] = []
    iface = _make_iface(_FakeIPCBackend(open_schematics), calls)
    result = iface.handle_command(command, params)
    return result, calls


@pytest.fixture(autouse=True)
def _guard_defaults(monkeypatch):
    monkeypatch.setattr(kicad_interface, "ALLOW_OPEN_SCHEMATIC_EDITS", False)
    monkeypatch.setattr(kicad_interface.interactive_schematic, "INTERACTIVE_SCHEMATIC", False)
    monkeypatch.setattr(KiCADProcessManager, "is_running", staticmethod(lambda: False))


@pytest.fixture
def open_project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "proj.kicad_pro").write_text("{}")
    (root / "proj.kicad_sch").write_text(_sch_text(), encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "command, extra",
    [
        ("add_bus", {"points": [[0, 0], [10.16, 0]]}),
        ("add_bus_entry", {"x": 5.08, "y": 2.54}),
        (
            "delete_bus",
            {"start": {"x": 0, "y": 0}, "end": {"x": 10.16, "y": 0}},
        ),
        ("add_junction", {"x": 1.27, "y": 1.27}),
        ("rename_schematic_net", {"oldName": "A", "newName": "B"}),
    ],
)
def test_mutating_commands_refused_while_schematic_open(
    open_project, command, extra
):
    path = open_project / "proj.kicad_sch"
    before = path.read_bytes()

    result, calls = _run_guarded(
        [{"name": "proj.kicad_sch", "path": ""}],
        command,
        {"schematicPath": str(path), **extra},
    )

    assert result["success"] is False
    assert result["schematicOpenInKicad"] is True
    assert "KICAD_ALLOW_OPEN_SCHEMATIC_EDITS" in result["errorDetails"]
    assert calls == []
    assert path.read_bytes() == before


def test_rename_dry_run_allowed_while_schematic_open(open_project):
    path = open_project / "proj.kicad_sch"

    result, calls = _run_guarded(
        [{"name": "proj.kicad_sch", "path": ""}],
        "rename_schematic_net",
        {
            "schematicPath": str(path),
            "oldName": "A",
            "newName": "B",
            "dryRun": True,
        },
    )

    assert result["success"] is True
    assert len(calls) == 1


def test_list_buses_allowed_while_schematic_open(open_project):
    path = open_project / "proj.kicad_sch"

    result, calls = _run_guarded(
        [{"name": "proj.kicad_sch", "path": ""}],
        "list_buses",
        {"schematicPath": str(path)},
    )

    assert result["success"] is True
    assert len(calls) == 1
