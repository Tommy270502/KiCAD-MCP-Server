"""Tests for commands/libcheck.py — stackup, library-table and board-structure
audits.  Fixtures are hand-written KiCad S-expressions; no pcbnew is involved.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

from commands import libcheck as lc  # noqa: E402

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

DEFAULT_LAYERS = """(layers
  (0 "F.Cu" signal)
  (31 "B.Cu" signal)
  (36 "B.SilkS" user "B.Silkscreen")
  (37 "F.SilkS" user "F.Silkscreen")
  (38 "B.Mask" user)
  (39 "F.Mask" user)
  (44 "Edge.Cuts" user)
  (46 "B.CrtYd" user "B.Courtyard")
  (47 "F.CrtYd" user "F.Courtyard")
  (48 "B.Fab" user)
  (49 "F.Fab" user)
)"""

FOUR_LAYER_TABLE = """(layers
  (0 "F.Cu" signal)
  (1 "In1.Cu" signal)
  (2 "In2.Cu" signal)
  (31 "B.Cu" signal)
  (44 "Edge.Cuts" user)
)"""


def make_board(
    *,
    layers=DEFAULT_LAYERS,
    stackup=None,
    thickness=1.6,
    nets=((0, ""), (1, "GND"), (2, "VCC")),
    footprints="",
    segments="",
    vias="",
    zones="",
    setup_extra="",
):
    setup = setup_extra
    if stackup is not None:
        setup += f" (stackup {stackup})"
    parts = [
        f'(kicad_pcb (version 20260206) (generator "test") '
        f"(general (thickness {thickness})) {layers} (setup {setup})"
    ]
    for code, name in nets:
        parts.append(f' (net {code} "{name}")')
    for chunk in (footprints, segments, vias, zones):
        if chunk:
            parts.append(chunk)
    return "\n".join(parts) + "\n)\n"


def fp_node(ref, lib_id="MyFp:R", pad_net=(1, "GND"), x=10, y=10, include_reference=True):
    reference = (
        f' (property "Reference" "{ref}" (at 0 1) (layer "F.SilkS"))' if include_reference else ""
    )
    net_code, net_name = pad_net
    return (
        f' (footprint "{lib_id}" (layer "F.Cu") (at {x} {y})'
        f'{reference} (property "Value" "10k" (at 0 -1) (layer "F.Fab"))'
        f' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") '
        f'(net {net_code} "{net_name}")))'
    )


def segment_node(layer="F.Cu", width=0.2, net=1, start=(0, 0), end=(10, 0)):
    return (
        f" (segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) "
        f'(width {width}) (layer "{layer}") (net {net}))'
    )


def via_node(layer_pair=("F.Cu", "B.Cu"), size=0.8, drill=0.4, net=1, at=(1, 1)):
    layers = " ".join(f'"{name}"' for name in layer_pair)
    return (
        f" (via (at {at[0]} {at[1]}) (size {size}) (drill {drill}) "
        f"(layers {layers}) (net {net}))"
    )


def zone_node(layer="F.Cu", net=1):
    return (
        f' (zone (net {net} "GND") (layer "{layer}") '
        "(polygon (pts (xy 0 0) (xy 10 0) (xy 10 10) (xy 0 10))))"
    )


def write_board(tmp_path, name="test.kicad_pcb", **kwargs):
    path = tmp_path / name
    path.write_text(make_board(**kwargs), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# audit_stackup
# ---------------------------------------------------------------------------

SYMMETRIC_STACKUP = """
  (layer "F.SilkS" (type "Top Silk Screen"))
  (layer "F.Paste" (type "Top Solder Paste"))
  (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
  (layer "F.Cu" (type "copper") (thickness 0.035 locked))
  (layer "dielectric 1" (type "core") (thickness 1.53))
  (layer "B.Cu" (type "copper") (thickness 0.035))
  (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
  (layer "B.Paste" (type "Bottom Solder Paste"))
  (layer "B.SilkS" (type "Bottom Silk Screen"))
"""


def test_audit_stackup_symmetric_ok(tmp_path):
    path = write_board(tmp_path, stackup=SYMMETRIC_STACKUP, thickness=1.6)
    result = lc.audit_stackup(path)
    assert result["success"] is True
    assert result["verdict"] == "ok"
    assert result["stackup_present"] is True
    assert result["copper_layer_count"] == 2
    assert [layer["name"] for layer in result["copper_layers"]] == ["F.Cu", "B.Cu"]
    assert result["copper_layers"][0]["number"] == 0
    assert result["copper_layers"][0]["type"] == "signal"
    # locked suffix is tolerated on a thickness value
    assert len(result["stackup_layers"]) == 9
    assert result["stackup_layers"][3] == {
        "name": "F.Cu",
        "type": "copper",
        "thicknessMm": 0.035,
    }
    assert result["total_thickness_mm"] == 1.62
    assert result["copper_dielectric_total_mm"] == 1.6
    assert result["thickness_diff_mm"] == 0.0
    assert result["flags"] == []
    assert "F.SilkS" in result["layers_missing_thickness"]
    assert isinstance(result["coverage"], dict)


def test_audit_stackup_missing_is_warning_not_failure(tmp_path):
    path = write_board(tmp_path, stackup=None)
    result = lc.audit_stackup(path)
    assert result["success"] is True
    assert result["stackup_present"] is False
    assert result["verdict"] == "ok"
    assert result["stackup_layers"] == []
    assert result["total_thickness_mm"] is None
    assert result["thickness_diff_mm"] is None
    kinds = {flag["kind"] for flag in result["flags"]}
    assert "missing_stackup" in kinds
    assert all(flag["severity"] != "error" for flag in result["flags"])


MISMATCHED_STACKUP = """
  (layer "F.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 1" (type "prepreg") (thickness 0.2))
  (layer "In1.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 2" (type "core") (thickness 0.4))
  (layer "In2.Cu" (type "copper") (thickness 0.035))
  (layer "dielectric 3" (type "prepreg") (thickness 0.1))
  (layer "B.Cu" (type "copper") (thickness 0.035))
"""


def test_audit_stackup_mismatch_and_asymmetry_are_issues(tmp_path):
    path = write_board(tmp_path, stackup=MISMATCHED_STACKUP, thickness=1.6)
    result = lc.audit_stackup(path)
    assert result["success"] is True
    assert result["verdict"] == "issues"
    kinds = {flag["kind"] for flag in result["flags"]}
    assert "copper_count_mismatch" in kinds
    assert "thickness_mismatch" in kinds
    assert "asymmetric_buildup" in kinds
    asymmetric = next(f for f in result["flags"] if f["kind"] == "asymmetric_buildup")
    assert asymmetric["heuristic"] is True
    assert asymmetric["severity"] == "warning"
    copper_flag = next(f for f in result["flags"] if f["kind"] == "copper_count_mismatch")
    assert copper_flag["severity"] == "error"
    assert result["copper_dielectric_total_mm"] == pytest.approx(0.84)
    assert result["thickness_diff_mm"] == pytest.approx(-0.76)


INVALID_STACKUP = """
  (layer "F.Cu" (type "copper") (thickness 0))
  (layer "dielectric 1" (type "core") (thickness 0.7))
  (layer "B.Cu" (type "copper"))
"""


def test_audit_stackup_invalid_and_missing_thickness(tmp_path):
    path = write_board(tmp_path, stackup=INVALID_STACKUP, thickness=0.7)
    result = lc.audit_stackup(path)
    assert result["success"] is True
    assert result["verdict"] == "issues"
    kinds = {flag["kind"] for flag in result["flags"]}
    assert "invalid_thickness" in kinds
    assert "missing_thickness" in kinds
    invalid = next(f for f in result["flags"] if f["kind"] == "invalid_thickness")
    assert invalid["layers"][0]["name"] == "F.Cu"
    assert "B.Cu" in result["layers_missing_thickness"]


def test_audit_stackup_malformed_file_fails_cleanly(tmp_path):
    path = tmp_path / "broken.kicad_pcb"
    path.write_text("(kicad_pcb (version 1) (layers", encoding="utf-8")
    result = lc.audit_stackup(path)
    assert result["success"] is False
    assert "message" in result
    assert isinstance(result["coverage"], dict)


# ---------------------------------------------------------------------------
# audit_library_tables
# ---------------------------------------------------------------------------


def fp_table(rows):
    body = "".join(
        f'\t(lib (name "{name}") (type "{typ}") (uri "{uri}") (options "") (descr ""))\n'
        for name, typ, uri in rows
    )
    return f"(fp_lib_table\n\t(version 7)\n{body})\n"


def sym_table(rows):
    return fp_table(rows).replace("fp_lib_table", "sym_lib_table")


@pytest.fixture
def lib_project(tmp_path, monkeypatch):
    """A fake project + fake HOME with project and global library tables."""
    home = tmp_path / "home"
    (home / "tilde_lib.pretty").mkdir(parents=True)
    (home / "tilde_lib.pretty" / "T.kicad_mod").write_text("(module T)\n", encoding="utf-8")

    project = tmp_path / "project"
    libs = project / "libs"
    (libs / "MyFp.pretty").mkdir(parents=True)
    (libs / "MyFp.pretty" / "R_0603.kicad_mod").write_text("(module R_0603)\n", encoding="utf-8")
    (libs / "Empty.pretty").mkdir(parents=True)
    (libs / "MySym.kicad_sym").write_text("(kicad_symbol_lib (version 1))\n", encoding="utf-8")

    (project / "fp-lib-table").write_text(
        fp_table(
            [
                ("MyFp", "KiCad", "${KIPRJMOD}/libs/MyFp.pretty"),
                ("GoneFp", "KiCad", "${KIPRJMOD}/libs/Gone.pretty"),
                ("EmptyFp", "KiCad", "${KIPRJMOD}/libs/Empty.pretty"),
                ("Remote", "GitHub", "https://example.com/libs.git"),
                ("TildeFp", "KiCad", "~/tilde_lib.pretty"),
            ]
        ),
        encoding="utf-8",
    )
    (project / "sym-lib-table").write_text(
        sym_table(
            [
                ("MySym", "KiCad", "${KIPRJMOD}/libs/MySym.kicad_sym"),
                ("MissingSym", "KiCad", "${KIPRJMOD}/libs/Missing.kicad_sym"),
            ]
        ),
        encoding="utf-8",
    )

    # Global table: a KiCad-type library behind ${KICAD10_FOOTPRINT_DIR}.
    global_fp_dir = tmp_path / "global-fp"
    (global_fp_dir / "GlobalFp.pretty").mkdir(parents=True)
    (global_fp_dir / "GlobalFp.pretty" / "G.kicad_mod").write_text("(module G)\n", encoding="utf-8")
    config_dir = home / ".config" / "kicad" / "10.0"
    config_dir.mkdir(parents=True)
    (config_dir / "fp-lib-table").write_text(
        fp_table(
            [
                ("GlobalFp", "KiCad", "${KICAD10_FOOTPRINT_DIR}/GlobalFp.pretty"),
                ("StockTable", "Table", "${KICAD10_TEMPLATE_DIR}/fp-lib-table"),
            ]
        ),
        encoding="utf-8",
    )

    board = project / "test.kicad_pcb"
    board.write_text(
        make_board(
            footprints="\n".join(
                [
                    fp_node("R1", lib_id="MyFp:R_0603"),
                    fp_node("C1", lib_id="GlobalFp:G"),
                    fp_node("U1", lib_id="UnresolvedLib:Foo"),
                ]
            )
        ),
        encoding="utf-8",
    )
    schematic = project / "test.kicad_sch"
    schematic.write_text(
        '(kicad_sch (version 20250114) (generator "test") (lib_symbols)\n'
        ' (symbol (lib_id "MySym:R") (at 0 0 0) (property "Reference" "R1") '
        '(property "Value" "10k"))\n'
        ' (symbol (lib_id "UnresolvedSym:Buf") (at 0 20 0) (property "Reference" "U1") '
        '(property "Value" "BUF"))\n'
        ")\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KICAD10_FOOTPRINT_DIR", str(global_fp_dir))
    for var in (
        "KICAD10_SYMBOL_DIR",
        "KICAD_FOOTPRINT_DIR",
        "KICAD_SYMBOL_DIR",
        "KICAD_CONFIG_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    return {
        "home": home,
        "project": project,
        "board": board,
        "schematic": schematic,
        "config_dir": config_dir,
    }


def test_audit_library_tables_project_and_global(lib_project):
    project = lib_project["project"]
    result = lc.audit_library_tables(project, lib_project["board"], lib_project["schematic"])
    assert result["success"] is True
    assert result["verdict"] == "issues"
    assert isinstance(result["coverage"], dict)

    by_kind_source = {(t["kind"], t["source"]): t for t in result["tables"]}
    assert set(by_kind_source) == {
        ("footprint", "project"),
        ("symbol", "project"),
        ("footprint", "global"),
    }

    project_fp = by_kind_source[("footprint", "project")]
    assert project_fp["entry_count"] == 5
    assert project_fp["path"] == str(project / "fp-lib-table")
    statuses = {entry["name"]: entry["status"] for entry in project_fp["entries"]}
    assert statuses["MyFp"] == "ok"
    assert statuses["GoneFp"] == "missing"
    assert statuses["EmptyFp"] == "empty"
    assert statuses["Remote"] == "not_checked"
    assert statuses["TildeFp"] == "ok"  # ~ expanded
    assert len(project_fp["missing_paths"]) == 1
    assert project_fp["missing_paths"][0].endswith("libs/Gone.pretty")
    assert len(project_fp["empty_paths"]) == 1
    assert project_fp["not_checked"][0]["name"] == "Remote"

    project_sym = by_kind_source[("symbol", "project")]
    assert project_sym["entry_count"] == 2
    assert any(p.endswith("libs/Missing.kicad_sym") for p in project_sym["missing_paths"])

    global_fp = by_kind_source[("footprint", "global")]
    assert global_fp["entry_count"] == 2
    global_statuses = {entry["name"]: entry["status"] for entry in global_fp["entries"]}
    assert global_statuses["GlobalFp"] == "ok"  # ${KICAD10_FOOTPRINT_DIR} expanded
    assert global_statuses["StockTable"] == "not_checked"  # type Table
    assert global_fp["missing_paths"] == []

    assert result["referenced_not_in_tables"] == {
        "footprints": ["UnresolvedLib"],
        "symbols": ["UnresolvedSym"],
    }
    assert result["summary"]["board_footprints"] == 3
    assert result["summary"]["schematic_symbols"] == 2
    assert result["summary"]["project_tables"] == 2
    assert result["summary"]["global_tables"] == 1


def test_audit_library_tables_resolves_project_path_from_file(lib_project):
    result = lc.audit_library_tables(lib_project["board"])
    assert result["success"] is True
    assert result["project_dir"] == str(lib_project["project"])
    assert any(t["source"] == "project" for t in result["tables"])
    assert result["referenced_not_in_tables"] == {"footprints": [], "symbols": []}
    assert result["summary"]["board_footprints"] == 0


def test_audit_library_tables_no_tables_is_incomplete(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    project = tmp_path / "empty_project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    result = lc.audit_library_tables(project)
    assert result["success"] is True
    assert result["verdict"] == "INCOMPLETE"
    assert result["tables"] == []
    assert result["notes"]


def test_audit_library_tables_unparseable_board_is_incomplete(lib_project, tmp_path):
    bad_board = tmp_path / "bad.kicad_pcb"
    bad_board.write_text("(kicad_pcb (version 1)", encoding="utf-8")
    result = lc.audit_library_tables(lib_project["project"], bad_board)
    assert result["success"] is True
    assert result["verdict"] == "INCOMPLETE"
    assert result["read_errors"][0]["role"] == "board"
    assert isinstance(result["coverage"], dict)


# ---------------------------------------------------------------------------
# validate_board_file
# ---------------------------------------------------------------------------

GOOD_FOOTPRINT = fp_node("R1", pad_net=(2, "VCC"))


def valid_board(**overrides):
    kwargs = {
        "footprints": GOOD_FOOTPRINT,
        "segments": segment_node(layer="F.Cu", width=0.2, net=1),
        "vias": via_node(layer_pair=("F.Cu", "B.Cu"), size=0.8, drill=0.4, net=1),
        "zones": zone_node(layer="F.Cu", net=1),
    }
    kwargs.update(overrides)
    return make_board(**kwargs)


def write_valid_board(tmp_path, name="valid.kicad_pcb", **overrides):
    path = tmp_path / name
    path.write_text(valid_board(**overrides), encoding="utf-8")
    return path


def kinds(items):
    return {item["kind"] for item in items}


def test_validate_board_file_good_board(tmp_path):
    path = write_valid_board(tmp_path)
    result = lc.validate_board_file(path)
    assert result["success"] is True
    assert result["valid"] is True
    assert result["errors"] == []
    assert result["warnings"] == []
    assert result["counts"] == {
        "footprints": 1,
        "pads": 1,
        "segments": 1,
        "vias": 1,
        "zones": 1,
        "nets": 3,
    }
    assert "F.Cu" in result["declared_layers"]
    assert "B.Cu" in result["declared_layers"]
    assert isinstance(result["coverage"], dict)


def test_validate_board_file_unknown_segment_layer(tmp_path):
    path = write_valid_board(tmp_path, segments=segment_node(layer="In9.Cu", width=0.2, net=1))
    result = lc.validate_board_file(path)
    assert result["success"] is True
    assert result["valid"] is False
    unknown = [e for e in result["errors"] if e["kind"] == "unknown_layer"]
    assert unknown and unknown[0]["layer"] == "In9.Cu"


def test_validate_board_file_unknown_net_codes(tmp_path):
    path = write_valid_board(
        tmp_path,
        footprints=fp_node("R1", pad_net=(9, "NOPE")),
        segments=segment_node(layer="F.Cu", width=0.2, net=99),
        vias=via_node(size=0.8, drill=0.4, net=77),
    )
    result = lc.validate_board_file(path)
    assert result["success"] is True
    assert result["valid"] is False
    net_errors = [e for e in result["errors"] if e["kind"] == "unknown_net_code"]
    assert {e["context"].split("[")[0] for e in net_errors} == {"segment", "via", "pad"}
    assert {e["net_code"] for e in net_errors} == {99, 77, 9}


def test_validate_board_file_name_only_net_reference(tmp_path):
    path = write_valid_board(
        tmp_path,
        segments="\n".join(
            [
                '(segment (start 0 0) (end 1 1) (width 0.2) (layer "F.Cu") (net "GND"))',
                '(segment (start 0 0) (end 2 2) (width 0.2) (layer "F.Cu") (net "NOPE"))',
            ]
        ),
    )
    result = lc.validate_board_file(path)
    assert result["valid"] is False
    name_errors = [e for e in result["errors"] if e["kind"] == "unknown_net_name"]
    assert len(name_errors) == 1
    assert name_errors[0]["net_name"] == "NOPE"
    assert result["counts"]["segments"] == 2


def test_validate_board_file_duplicate_and_missing_references(tmp_path):
    path = write_valid_board(
        tmp_path,
        footprints="\n".join(
            [
                fp_node("R1", x=10),
                fp_node("R1", x=20),
                fp_node("", lib_id="MyFp:C", x=30, include_reference=False),
            ]
        ),
    )
    result = lc.validate_board_file(path)
    assert result["valid"] is False
    assert "duplicate_reference" in kinds(result["errors"])
    dup = next(e for e in result["errors"] if e["kind"] == "duplicate_reference")
    assert dup["reference"] == "R1"
    assert dup["count"] == 2
    assert "missing_reference" in kinds(result["errors"])


def test_validate_board_file_bad_via_width_and_coordinates(tmp_path):
    path = write_valid_board(
        tmp_path,
        segments=(
            segment_node(layer="F.Cu", width=0, net=1)
            + "\n"
            + segment_node(layer="F.Cu", width=0.2, net=1, start=("nan", 0), end=(1, 1))
        ),
        vias="\n".join(
            [
                via_node(size=0.5, drill=0.48, net=1),  # 0.01 mm ring -> warning
                via_node(size=0.5, drill=0.9, net=1),  # drill > size -> error
            ]
        ),
    )
    result = lc.validate_board_file(path)
    assert result["valid"] is False
    assert "invalid_width" in kinds(result["errors"])
    assert "invalid_coordinate" in kinds(result["errors"])
    assert "via_drill_exceeds_size" in kinds(result["errors"])
    ring_warnings = [w for w in result["warnings"] if w["kind"] == "thin_annular_ring"]
    assert len(ring_warnings) == 1
    assert ring_warnings[0]["annular_ring_mm"] == pytest.approx(0.01)


def test_validate_board_file_missing_required_form_and_bad_via_layers(tmp_path):
    path = tmp_path / "no_setup.kicad_pcb"
    path.write_text(
        "(kicad_pcb (version 1) (general (thickness 1.6)) "
        '(layers (0 "F.Cu" signal) (31 "B.Cu" signal)) '
        '(net 0 "") (net 1 "GND") '
        '(via (at 1 1) (size 0.8) (drill 0.4) (layers "F.SilkS") (net 1)))\n',
        encoding="utf-8",
    )
    result = lc.validate_board_file(path)
    assert result["success"] is True
    assert result["valid"] is False
    assert "missing_required_form" in kinds(result["errors"])
    assert "via_layer_pair" in kinds(result["errors"])
    # F.SilkS is not declared in this minimal layers table at all.
    assert "unknown_layer" in kinds(result["errors"])


def test_validate_board_file_malformed_sexp(tmp_path):
    path = tmp_path / "malformed.kicad_pcb"
    path.write_text('(kicad_pcb (version 1) (layers (0 "F.Cu" signal)', encoding="utf-8")
    result = lc.validate_board_file(path)
    assert result["success"] is False
    assert "message" in result
    assert isinstance(result["coverage"], dict)
