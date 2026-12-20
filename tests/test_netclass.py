"""Tests for the project netclass manager tools (python/commands/netclass.py).

All fixtures are temporary ``.kicad_pro`` JSON files and hand-written board
S-expressions; no real KiCad / pcbnew is needed.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import netclass as nc  # noqa: E402
from commands.netclass_handlers import NetclassHandlersMixin  # noqa: E402


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _project():
    return {
        "board": {"design_settings": {"rules": {"min_clearance": 0.1}}},
        "meta": {"filename": "proj.kicad_pro", "version": 3},
        "net_settings": {
            "meta": {"version": 5},
            "net_colors": None,
            "netclass_assignments": None,
            "classes": [
                {
                    "name": "Default",
                    "clearance": 0.2,
                    "track_width": 0.2,
                    "via_diameter": 0.6,
                    "via_drill": 0.3,
                    "priority": 2147483647,
                    "pcb_color": "rgba(0, 0, 0, 0.000)",
                },
                {
                    "name": "Power",
                    "clearance": 0.5,
                    "track_width": 0.4,
                    "via_diameter": 0.8,
                    "via_drill": 0.4,
                    "priority": 0,
                },
            ],
            "netclass_patterns": [{"netclass": "Power", "pattern": "PWR*"}],
        },
    }


def _write_project(tmp_path, data=None, name="proj.kicad_pro"):
    path = tmp_path / name
    path.write_text(
        json.dumps(_project() if data is None else data, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_board(tmp_path, declared_nets, pad_nets=None, name="proj.kicad_pcb"):
    """Minimal kicad_pcb S-expr with top-level net declarations and pad nets."""
    declared = list(declared_nets)
    pads = list(pad_nets if pad_nets is not None else declared)
    all_names = []
    for net in declared + pads:
        if net not in all_names:
            all_names.append(net)
    codes = {net: idx + 1 for idx, net in enumerate(all_names)}
    parts = ['(kicad_pcb (version 20241211) (generator "test")']
    for net in declared:
        parts.append(f'  (net {codes[net]} "{net}")')
    parts.append(
        '  (footprint "Test:R_1" (layer "F.Cu") (at 0 0) '
        '(property "Reference" "R1") (property "Value" "1k")'
    )
    for idx, net in enumerate(pads):
        parts.append(
            f'    (pad "{idx + 1}" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
            f'(net {codes[net]} "{net}"))'
        )
    parts.append("  )")
    parts.append(")")
    path = tmp_path / name
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# list_netclasses
# ---------------------------------------------------------------------------


def test_list_reads_classes_and_patterns_from_file_or_directory(tmp_path):
    pro = _write_project(tmp_path)
    for arg in (str(pro), str(tmp_path)):
        result = nc.list_netclasses(arg)
        assert result["success"] is True
        assert result["projectFile"] == str(pro)
        assert result["path"] == str(pro)
        assert [c["name"] for c in result["classes"]] == ["Default", "Power"]
        default = result["classes"][0]
        power = result["classes"][1]
        assert default["is_default"] is True
        assert power["is_default"] is False
        # Only keys present in the project dict are returned (plus is_default).
        assert default["clearance"] == 0.2
        assert default["pcb_color"] == "rgba(0, 0, 0, 0.000)"
        assert "bus_width" not in default
        assert power["track_width"] == 0.4
        assert result["patterns"] == [{"netclass": "Power", "pattern": "PWR*"}]
        assert result["coverage"]["source"] == "project-json"
        assert result["coverage"]["boardParsed"] is False
        assert result["coverage"]["drcParsed"] is False
        assert "kicad_pro" in result["coverage"]["note"].lower()


def test_list_missing_net_settings_or_classes_returns_empty_with_note(tmp_path):
    pro = _write_project(tmp_path, {"meta": {"filename": "proj.kicad_pro"}})
    result = nc.list_netclasses(str(pro))
    assert result["success"] is True
    assert result["classes"] == []
    assert result["patterns"] == []
    assert "net_settings" in result["note"]
    assert result["coverage"]["boardParsed"] is False

    data = {"net_settings": {"classes": None, "netclass_patterns": None}}
    pro2 = _write_project(tmp_path, data, name="proj2.kicad_pro")
    result2 = nc.list_netclasses(str(pro2))
    assert result2["success"] is True
    assert result2["classes"] == []
    assert result2["patterns"] == []
    assert "classes" in result2["note"]
    assert "patterns" in result2["note"]


def test_list_accepts_multiple_projects_only_when_filename_matches_directory(tmp_path):
    proj_dir = tmp_path / "board"
    proj_dir.mkdir()
    matching = _write_project(proj_dir, name="board.kicad_pro")
    _write_project(proj_dir, name="other.kicad_pro")
    result = nc.list_netclasses(str(proj_dir))
    assert result["success"] is True
    assert result["projectFile"] == str(matching)

    ambiguous = tmp_path / "ambiguous"
    ambiguous.mkdir()
    _write_project(ambiguous, name="a.kicad_pro")
    _write_project(ambiguous, name="b.kicad_pro")
    result2 = nc.list_netclasses(str(ambiguous))
    assert result2["success"] is False
    assert "Multiple .kicad_pro" in result2["message"]


def test_list_path_errors_and_malformed_json_are_safe(tmp_path):
    missing = nc.list_netclasses(str(tmp_path / "nope.kicad_pro"))
    assert missing["success"] is False
    assert "does not exist" in missing["message"]

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    no_pro = nc.list_netclasses(str(empty_dir))
    assert no_pro["success"] is False
    assert "No .kicad_pro" in no_pro["message"]

    wrong_suffix = tmp_path / "board.txt"
    wrong_suffix.write_text("{}", encoding="utf-8")
    wrong = nc.list_netclasses(str(wrong_suffix))
    assert wrong["success"] is False
    assert ".kicad_pro" in wrong["message"]

    required = nc.list_netclasses(None)
    assert required["success"] is False
    assert "required" in required["message"]

    bad = tmp_path / "bad.kicad_pro"
    bad.write_text("{not valid json", encoding="utf-8")
    before = bad.read_text(encoding="utf-8")
    malformed = nc.list_netclasses(str(bad))
    assert malformed["success"] is False
    assert "JSON" in malformed["message"]
    assert bad.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# set_netclass
# ---------------------------------------------------------------------------


def test_set_netclass_creates_with_mapped_fields_and_preserves_project(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass(
        str(pro),
        "HV",
        {
            "clearanceMm": 0.6,
            "trackWidthMm": 0.5,
            "viaDiameterMm": 1.0,
            "viaDrillMm": 0.4,
            "microviaDiameterMm": 0.3,
            "microviaDrillMm": 0.1,
            "diffPairWidthMm": 0.25,
            "diffPairGapMm": 0.2,
            "priority": 2,
        },
    )
    assert result["success"] is True
    assert result["created"] is True
    assert result["updated"] is False
    assert result["changed"] is True
    assert result["projectFile"] == str(pro)
    assert result["class"] == {
        "name": "HV",
        "clearance": 0.6,
        "track_width": 0.5,
        "via_diameter": 1.0,
        "via_drill": 0.4,
        "microvia_diameter": 0.3,
        "microvia_drill": 0.1,
        "diff_pair_width": 0.25,
        "diff_pair_gap": 0.2,
        "priority": 2,
    }
    # No fabricated color/default keys on new classes.
    assert "pcb_color" not in result["class"]
    assert "bus_width" not in result["class"]

    data = _read(pro)
    assert data["board"]["design_settings"]["rules"]["min_clearance"] == 0.1
    assert data["net_settings"]["meta"] == {"version": 5}
    assert data["net_settings"]["net_colors"] is None
    hv = next(c for c in data["net_settings"]["classes"] if c["name"] == "HV")
    assert hv["clearance"] == 0.6 and hv["priority"] == 2
    assert [c["name"] for c in data["net_settings"]["classes"]] == [
        "Default",
        "Power",
        "HV",
    ]
    assert [p.name for p in tmp_path.iterdir()] == ["proj.kicad_pro"]
    assert pro.read_text(encoding="utf-8").endswith("\n")


def test_set_netclass_create_without_properties_has_only_name(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass(str(pro), "Sim", {})
    assert result["success"] is True
    assert result["created"] is True
    assert result["class"] == {"name": "Sim"}
    data = _read(pro)
    sim = next(c for c in data["net_settings"]["classes"] if c["name"] == "Sim")
    assert sim == {"name": "Sim"}


def test_set_netclass_updates_existing_and_keeps_unspecified_fields(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass(str(pro), "Power", {"clearanceMm": 0.8})
    assert result["success"] is True
    assert result["created"] is False
    assert result["updated"] is True
    assert result["changed"] is True
    assert result["class"]["clearance"] == 0.8
    assert result["class"]["track_width"] == 0.4  # untouched
    assert result["class"]["via_diameter"] == 0.8  # untouched
    assert result["class"]["priority"] == 0  # untouched
    data = _read(pro)
    power = next(c for c in data["net_settings"]["classes"] if c["name"] == "Power")
    assert power["clearance"] == 0.8
    assert power["track_width"] == 0.4
    assert len(data["net_settings"]["classes"]) == 2


def test_set_netclass_unchanged_update_skips_write(tmp_path):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass(str(pro), "Power", {"clearanceMm": 0.5})
    assert result["success"] is True
    assert result["created"] is False
    assert result["updated"] is True
    assert result["changed"] is False
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_uses_default_field_shape_when_creating_in_empty_project(tmp_path):
    pro = _write_project(tmp_path, {"meta": {"filename": "proj.kicad_pro"}})
    result = nc.set_netclass(str(pro), "HV", {"clearanceMm": 0.5})
    assert result["success"] is True
    data = _read(pro)
    assert data["net_settings"]["classes"] == [{"name": "HV", "clearance": 0.5}]


@pytest.mark.parametrize(
    "name",
    ["", "   ", "Bad/Name", "Bad Name", "Bad\nName", None, 42],
)
def test_set_netclass_rejects_bad_names(tmp_path, name):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass(str(pro), name, {"clearanceMm": 0.5})
    assert result["success"] is False
    assert result["message"]
    assert pro.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "properties",
    [
        {"bogus": 1},
        {"clearanceMm": 0},
        {"clearanceMm": -0.2},
        {"clearanceMm": float("nan")},
        {"clearanceMm": float("inf")},
        {"clearanceMm": "0.2"},
        {"clearanceMm": True},
        {"priority": -1},
        {"priority": 1.5},
        {"priority": "1"},
        {"priority": True},
        None,
        "not-an-object",
    ],
)
def test_set_netclass_rejects_bad_properties(tmp_path, properties):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass(str(pro), "HV", properties)
    assert result["success"] is False
    assert result["message"]
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_refuses_malformed_json_and_leaves_file_intact(tmp_path):
    pro = tmp_path / "bad.kicad_pro"
    pro.write_text("{ not valid json", encoding="utf-8")
    result = nc.set_netclass(str(pro), "HV", {"clearanceMm": 0.5})
    assert result["success"] is False
    assert "JSON" in result["message"]
    assert pro.read_text(encoding="utf-8") == "{ not valid json"


def test_set_netclass_accepts_project_directory(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass(str(tmp_path), "HV", {"clearanceMm": 0.6})
    assert result["success"] is True
    assert result["projectFile"] == str(pro)
    assert any(c["name"] == "HV" for c in _read(pro)["net_settings"]["classes"])


# ---------------------------------------------------------------------------
# set_netclass_pattern
# ---------------------------------------------------------------------------


def test_set_netclass_pattern_add_appends_and_preserves_order(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass_pattern(str(pro), "Power", "HV_*")
    assert result["success"] is True
    assert result["action"] == "added"
    assert result["added"] is True
    assert result["removed"] == 0
    assert result["unchanged"] is False
    assert result["changed"] is True
    assert result["patterns"] == [
        {"netclass": "Power", "pattern": "PWR*"},
        {"netclass": "Power", "pattern": "HV_*"},
    ]
    assert result["coverage"]["patternOrderMatters"] is True
    assert result["coverage"]["boardParsed"] is False
    data = _read(pro)
    assert data["net_settings"]["netclass_patterns"] == [
        {"netclass": "Power", "pattern": "PWR*"},
        {"netclass": "Power", "pattern": "HV_*"},
    ]
    assert data["board"]["design_settings"]["rules"]["min_clearance"] == 0.1
    assert data["net_settings"]["net_colors"] is None


def test_set_netclass_pattern_initializes_null_patterns_list(tmp_path):
    data = _project()
    data["net_settings"]["netclass_patterns"] = None
    pro = _write_project(tmp_path, data)
    result = nc.set_netclass_pattern(str(pro), "Power", "PWR*")
    assert result["success"] is True
    assert result["patterns"] == [{"netclass": "Power", "pattern": "PWR*"}]
    assert _read(pro)["net_settings"]["netclass_patterns"] == [
        {"netclass": "Power", "pattern": "PWR*"}
    ]


def test_set_netclass_pattern_duplicate_same_class_is_idempotent(tmp_path):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass_pattern(str(pro), "Power", "PWR*")
    assert result["success"] is True
    assert result["unchanged"] is True
    assert result["changed"] is False
    assert result["added"] is False
    assert result["action"] == "unchanged"
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_pattern_duplicate_other_class_is_conflict(tmp_path):
    pro = _write_project(tmp_path)
    assert nc.set_netclass(str(pro), "HighSpeed", {"clearanceMm": 0.3})["success"]
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass_pattern(str(pro), "HighSpeed", "PWR*")
    assert result["success"] is False
    assert result.get("conflict") is True
    assert result["existingNetclass"] == "Power"
    assert "Power" in result["message"]
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_pattern_add_requires_existing_class(tmp_path):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass_pattern(str(pro), "DoesNotExist", "FOO*")
    assert result["success"] is False
    assert "not defined" in result["message"]
    assert pro.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("pattern", ["", "   ", "BAD\nPAT", "BAD\tPAT", "BAD\rPAT", None])
def test_set_netclass_pattern_rejects_bad_patterns(tmp_path, pattern):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass_pattern(str(pro), "Power", pattern)
    assert result["success"] is False
    assert result["message"]
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_pattern_allows_spaces_and_wildcards(tmp_path):
    pro = _write_project(tmp_path)
    result = nc.set_netclass_pattern(str(pro), "Power", "/TERM NEG*")
    assert result["success"] is True
    assert result["patterns"][-1] == {"netclass": "Power", "pattern": "/TERM NEG*"}


def test_set_netclass_pattern_remove_existing_pair(tmp_path):
    pro = _write_project(tmp_path)
    assert nc.set_netclass_pattern(str(pro), "Power", "HV_*")["success"]
    result = nc.set_netclass_pattern(str(pro), "Power", "HV_*", remove=True)
    assert result["success"] is True
    assert result["action"] == "removed"
    assert result["removed"] == 1
    assert result["changed"] is True
    assert result["patterns"] == [{"netclass": "Power", "pattern": "PWR*"}]
    assert _read(pro)["net_settings"]["netclass_patterns"] == [
        {"netclass": "Power", "pattern": "PWR*"}
    ]


def test_set_netclass_pattern_remove_missing_pair_fails_without_write(tmp_path):
    pro = _write_project(tmp_path)
    before = pro.read_text(encoding="utf-8")
    result = nc.set_netclass_pattern(str(pro), "Power", "NOPE*", remove=True)
    assert result["success"] is False
    assert result["removed"] == 0
    assert result["unchanged"] is True
    assert "not assigned" in result["message"]
    assert pro.read_text(encoding="utf-8") == before


def test_set_netclass_pattern_remove_allows_stale_class_and_removes_all_matches(tmp_path):
    data = _project()
    data["net_settings"]["netclass_patterns"] = [
        {"netclass": "OldClass", "pattern": "OLD*"},
        {"netclass": "Power", "pattern": "PWR*"},
        {"netclass": "OldClass", "pattern": "OLD*"},
    ]
    pro = _write_project(tmp_path, data)
    result = nc.set_netclass_pattern(str(pro), "OldClass", "OLD*", remove=True)
    assert result["success"] is True
    assert result["removed"] == 2
    assert _read(pro)["net_settings"]["netclass_patterns"] == [
        {"netclass": "Power", "pattern": "PWR*"}
    ]


def test_set_netclass_pattern_refuses_malformed_json(tmp_path):
    pro = tmp_path / "bad.kicad_pro"
    pro.write_text("{not valid json", encoding="utf-8")
    before = pro.read_text(encoding="utf-8")
    add = nc.set_netclass_pattern(str(pro), "Power", "PWR*")
    remove = nc.set_netclass_pattern(str(pro), "Power", "PWR*", remove=True)
    assert add["success"] is False and "JSON" in add["message"]
    assert remove["success"] is False and "JSON" in remove["message"]
    assert pro.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# audit_netclass_coverage
# ---------------------------------------------------------------------------


def _audit_project():
    return {
        "board": {"design_settings": {"rules": {"min_clearance": 0.1}}},
        "meta": {"filename": "proj.kicad_pro", "version": 3},
        "net_settings": {
            "meta": {"version": 5},
            "net_colors": None,
            "classes": [
                {"name": "Default", "clearance": 0.2, "track_width": 0.2, "priority": 2147483647},
                {"name": "Power", "clearance": 0.5, "track_width": 0.4, "priority": 0},
                {"name": "HighSpeed", "clearance": 0.3, "track_width": 0.3, "priority": 1},
                {"name": "Unused", "clearance": 0.25, "track_width": 0.25, "priority": 2},
            ],
            "netclass_patterns": [
                {"netclass": "Power", "pattern": "PWR*"},
                {"netclass": "HighSpeed", "pattern": "SPI_*"},
                {"netclass": "Power", "pattern": "HV_*"},
                {"netclass": "HighSpeed", "pattern": "HV_*"},
                {"netclass": "Power", "pattern": "NOPE*"},
            ],
            "netclass_assignments": {"ASSIGNED1": ["Power"]},
        },
    }


def test_audit_comprehensive_board_reports_coverage_findings(tmp_path):
    pro = _write_project(tmp_path, _audit_project())
    board = _write_board(
        tmp_path,
        ["GND", "PWR_3V3", "PWR_5V", "SPI_CLK", "SPI_MOSI", "HV_A", "HV_B", "SIG1", "ASSIGNED1"],
        pad_nets=["GND", "PWR_3V3", "PWR_5V", "SPI_CLK", "SPI_MOSI", "HV_A", "HV_B", "SIG1", "ASSIGNED1", "PAD_ONLY"],
    )
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["verdict"] == "issues"
    assert result["boardParsed"] is True
    assert result["netCount"] == 10
    assert result["coverage"]["boardStep"] == "parsed"
    assert "first matching" in result["coverage"]["resolution"].lower()

    power = result["perClass"]["Power"]
    assert power["count"] == 5
    assert set(power["nets"]) == {"ASSIGNED1", "HV_A", "HV_B", "PWR_3V3", "PWR_5V"}
    assert power["patternCount"] == 3
    assert power["assignmentCount"] == 1
    highspeed = result["perClass"]["HighSpeed"]
    assert highspeed["count"] == 2
    assert set(highspeed["nets"]) == {"SPI_CLK", "SPI_MOSI"}
    default = result["perClass"]["Default"]
    assert default["count"] == 3
    assert set(default["nets"]) == {"GND", "PAD_ONLY", "SIG1"}

    assert result["unassigned"]["count"] == 3
    assert set(result["unassigned"]["nets"]) == {"GND", "PAD_ONLY", "SIG1"}
    assert result["unassigned"]["truncated"] is False
    assert result["unassigned"]["fallbackClass"] == "Default"

    assert result["patternsWithNoMatches"] == [{"netclass": "Power", "pattern": "NOPE*"}]
    assert result["classesWithoutMembershipRules"] == ["Unused"]
    assert result["duplicatePatterns"] == [
        {
            "pattern": "HV_*",
            "netclasses": ["Power", "HighSpeed"],
            "entries": 2,
            "acrossClasses": True,
        }
    ]
    multi_by_net = {item["net"]: item for item in result["multiMatchNets"]}
    assert set(multi_by_net) == {"HV_A", "HV_B"}
    assert multi_by_net["HV_A"]["winner"] == "Power"
    assert multi_by_net["HV_A"]["distinctClasses"] is True
    assert [m["pattern"] for m in multi_by_net["HV_A"]["matches"]] == ["HV_*", "HV_*"]
    assert result["multiMatchCount"] == 2

    issue_types = [issue["type"] for issue in result["issues"]]
    assert issue_types.count("duplicate_pattern") == 1
    assert issue_types.count("class_without_membership_rules") == 1
    assert issue_types.count("pattern_matches_no_nets") == 1
    assert issue_types.count("multi_match_net") == 2


def test_audit_clean_board_is_ok_even_with_default_unassigned_nets(tmp_path):
    data = {
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2},
                {"name": "Power", "clearance": 0.5},
            ],
            "netclass_patterns": [{"netclass": "Power", "pattern": "PWR*"}],
            "netclass_assignments": None,
        }
    }
    pro = _write_project(tmp_path, data)
    board = _write_board(tmp_path, ["PWR_3V3", "PWR_5V", "GND"])
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["issues"] == []
    assert result["perClass"]["Power"]["count"] == 2
    assert result["unassigned"]["count"] == 1
    assert result["unassigned"]["nets"] == ["GND"]
    assert result["classesWithoutMembershipRules"] == []
    assert result["duplicatePatterns"] == []
    assert result["multiMatchNets"] == []


def test_audit_first_match_precedence_with_overlapping_patterns(tmp_path):
    data = {
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2},
                {"name": "A", "clearance": 0.3},
                {"name": "B", "clearance": 0.4},
            ],
            "netclass_patterns": [
                {"netclass": "A", "pattern": "NET*"},
                {"netclass": "B", "pattern": "NET1"},
            ],
            "netclass_assignments": None,
        }
    }
    pro = _write_project(tmp_path, data)
    board = _write_board(tmp_path, ["NET1", "NET2"])
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["verdict"] == "issues"
    assert result["perClass"]["A"]["count"] == 2
    assert result["perClass"]["B"]["count"] == 0
    assert result["multiMatchCount"] == 1
    multi = result["multiMatchNets"][0]
    assert multi["net"] == "NET1"
    assert multi["winner"] == "A"
    assert [(m["pattern"], m["netclass"]) for m in multi["matches"]] == [
        ("NET*", "A"),
        ("NET1", "B"),
    ]
    assert [issue["type"] for issue in result["issues"]] == ["multi_match_net"]


def test_audit_without_board_uses_project_assignments_and_marks_not_run(tmp_path):
    data = {
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2},
                {"name": "Power", "clearance": 0.5},
            ],
            "netclass_patterns": [{"netclass": "Power", "pattern": "PWR*"}],
            "netclass_assignments": {"PWR_3V3": ["Power"]},
        }
    }
    pro = _write_project(tmp_path, data)
    result = nc.audit_netclass_coverage(str(pro))
    assert result["success"] is True
    assert result["boardParsed"] is False
    assert result["verdict"] == "ok"
    assert result["netCount"] == 1
    assert result["perClass"]["Power"]["count"] == 1
    assert result["perClass"]["Power"]["nets"] == ["PWR_3V3"]
    assert result["coverage"]["boardPath"] is None
    assert result["coverage"]["boardStep"].startswith("not-run")
    assert "assignments" in result["coverage"]["netSource"]
    assert result["issues"] == []


def test_audit_exact_escaped_assignment_pattern_matches_real_net(tmp_path):
    data = {
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.2},
                {"name": "Power", "clearance": 0.5},
            ],
            "netclass_patterns": [],
            "netclass_assignments": {"HV+": ["Power"]},
        }
    }
    pro = _write_project(tmp_path, data)
    board = _write_board(tmp_path, ["HV+", "HV", "HVV"])
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["perClass"]["Power"]["nets"] == ["HV+"]
    assert result["unassigned"]["count"] == 2
    assert set(result["unassigned"]["nets"]) == {"HV", "HVV"}
    assert result["verdict"] == "ok"


def test_audit_unreadable_board_reports_incomplete(tmp_path):
    pro = _write_project(tmp_path)
    missing_board = tmp_path / "missing.kicad_pcb"
    result = nc.audit_netclass_coverage(str(pro), str(missing_board))
    assert result["success"] is True
    assert result["verdict"] == "INCOMPLETE"
    assert result["boardParsed"] is False
    assert "not found" in result["boardError"]
    assert result["coverage"]["boardStep"].startswith("not-run")
    assert result["coverage"]["boardParsed"] is False

    bad_board = tmp_path / "bad.kicad_pcb"
    bad_board.write_text("(kicad_pcb (broken", encoding="utf-8")
    result2 = nc.audit_netclass_coverage(str(pro), str(bad_board))
    assert result2["success"] is True
    assert result2["verdict"] == "INCOMPLETE"
    assert result2["boardParsed"] is False
    assert "Cannot parse board" in result2["boardError"]

    not_board = tmp_path / "not_board.kicad_pcb"
    not_board.write_text("(foo bar)", encoding="utf-8")
    result3 = nc.audit_netclass_coverage(str(pro), str(not_board))
    assert result3["verdict"] == "INCOMPLETE"
    assert "not a kicad_pcb" in result3["boardError"]


def test_audit_unassigned_net_list_is_capped_at_50(tmp_path):
    nets = [f"NET_{i:02d}" for i in range(55)]
    data = {
        "net_settings": {
            "classes": [{"name": "Default", "clearance": 0.2}],
            "netclass_patterns": [],
            "netclass_assignments": None,
        }
    }
    pro = _write_project(tmp_path, data)
    board = _write_board(tmp_path, nets)
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["unassigned"]["count"] == 55
    assert len(result["unassigned"]["nets"]) == 50
    assert result["unassigned"]["truncated"] is True
    assert result["perClass"]["Default"]["count"] == 55


def test_audit_reports_unknown_class_references(tmp_path):
    data = {
        "net_settings": {
            "classes": [{"name": "Default", "clearance": 0.2}],
            "netclass_patterns": [{"netclass": "Ghost", "pattern": "X*"}],
            "netclass_assignments": {"NET": ["Phantom"]},
        }
    }
    pro = _write_project(tmp_path, data)
    board = _write_board(tmp_path, ["NET", "X1"])
    result = nc.audit_netclass_coverage(str(pro), str(board))
    assert result["success"] is True
    assert result["verdict"] == "issues"
    refs = result["patternsReferencingUnknownClasses"]
    assert {(r["netclass"], r["source"]) for r in refs} == {
        ("Ghost", "netclass_patterns"),
        ("Phantom", "netclass_assignments"),
    }
    types = [issue["type"] for issue in result["issues"]]
    assert types.count("unknown_class_reference") == 2
    assert result["perClass"]["Ghost"]["defined"] is False
    assert result["perClass"]["Ghost"]["nets"] == ["X1"]
    assert result["perClass"]["Phantom"]["defined"] is False
    assert result["perClass"]["Phantom"]["nets"] == ["NET"]


def test_audit_malformed_project_json_is_safe(tmp_path):
    pro = tmp_path / "bad.kicad_pro"
    pro.write_text("{nope", encoding="utf-8")
    before = pro.read_text(encoding="utf-8")
    result = nc.audit_netclass_coverage(str(pro))
    assert result["success"] is False
    assert "JSON" in result["message"]
    assert pro.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Handler mixin wiring
# ---------------------------------------------------------------------------


class _HandlerInterface(NetclassHandlersMixin):
    pass


def test_handler_mixin_delegates_and_wraps_errors(tmp_path):
    pro = _write_project(tmp_path)
    iface = _HandlerInterface()

    listed = iface._handle_list_netclasses({"projectPath": str(pro)})
    assert listed["success"] is True
    assert [c["name"] for c in listed["classes"]] == ["Default", "Power"]

    created = iface._handle_set_netclass(
        {"projectPath": str(pro), "name": "HV", "properties": {"clearanceMm": 0.6}}
    )
    assert created["success"] is True and created["created"] is True

    added = iface._handle_set_netclass_pattern(
        {"projectPath": str(pro), "netClass": "HV", "pattern": "HV_*"}
    )
    assert added["success"] is True and added["patterns"][-1]["pattern"] == "HV_*"

    audit = iface._handle_audit_netclass_coverage({"projectPath": str(pro)})
    assert audit["success"] is True
    assert audit["boardParsed"] is False

    missing = iface._handle_list_netclasses({})
    assert missing["success"] is False
    assert "projectPath" in missing["message"]
