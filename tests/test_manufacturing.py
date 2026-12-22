"""Tests for the manufacturing tools: fab bundle export, package verification
and assembly drawings.

The CLI is injected into the pure helpers in ``commands/manufacturing.py`` so
all paths are deterministic on ``tmp_path`` without invoking kicad-cli.  One
integration test checks the installed kicad-cli version when available.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import manufacturing as m  # noqa: E402
from commands import manufacturing_handlers as mh  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def write_board(tmp_path: Path, refs=("R1", "R2"), name="board.kicad_pcb") -> Path:
    parts = [
        '(kicad_pcb (version 20241211) (generator "test")',
        ' (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (36 "B.SilkS" user) '
        '(37 "F.SilkS" user) (44 "Edge.Cuts" user))',
    ]
    for i, ref in enumerate(refs):
        uid = f"00000000-0000-0000-0000-{i + 1:012d}"
        parts.append(
            f' (footprint "Resistor_SMD:R_0402_1005Metric" (layer "F.Cu") (uuid "{uid}") '
            f'(at {10 + i} 10) '
            f'(property "Reference" "{ref}" (at 0 1) (layer "F.SilkS") (uuid "{uid}")) '
            f'(property "Value" "10k" (at 0 -1) (layer "F.Fab") (uuid "{uid}")))'
        )
    parts.append(")")
    path = tmp_path / name
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return path


def write_schematic(tmp_path: Path, name="board.kicad_sch") -> Path:
    path = tmp_path / name
    path.write_text('(kicad_sch (version 20241211) (generator "test"))\n', encoding="utf-8")
    return path


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def gerber_text(function: str = "Copper,L1,Top") -> str:
    header = f"%TF.FileFunction,{function}*%\n" if function else ""
    return (
        header
        + "%FSLAX46Y46*%\n"
        + "%MOMM*%\n"
        + "G04 test gerber*\n"
        + "G01*\n"
        + "X0Y0D02*\n" * 6
    )


def write_gerber(path: Path, function: str = "Copper,L1,Top") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(gerber_text(function), encoding="utf-8")


def write_manifest(pkg_dir: Path, *, include_zip: bool = False) -> Path:
    files = []
    for p in sorted(pkg_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.name == "manifest.json":
            continue
        if not include_zip and p.name.endswith(".zip"):
            continue
        files.append(
            {
                "path": p.relative_to(pkg_dir).as_posix(),
                "bytes": p.stat().st_size,
                "sha256": sha256(p),
            }
        )
    path = pkg_dir / "manifest.json"
    path.write_text(json.dumps({"files": files}, indent=2) + "\n", encoding="utf-8")
    return path


def standard_package(
    tmp_path: Path,
    name: str = "pkg",
    *,
    pos_refs=("R1", "R2"),
    include_pos: bool = True,
    with_manifest: bool = True,
) -> Path:
    pkg = tmp_path / name
    pkg.mkdir()
    write_gerber(pkg / "board-F_Cu.gtl", "Copper,L1,Top")
    write_gerber(pkg / "board-B_Cu.gbl", "Copper,L2,Bot")
    write_gerber(pkg / "board-F_Mask.gts", "Soldermask,Top")
    write_gerber(pkg / "board-B_Mask.gbs", "Soldermask,Bot")
    write_gerber(pkg / "board-F_Silkscreen.gto", "Legend,Top")
    write_gerber(pkg / "board-B_Silkscreen.gbo", "Legend,Bot")
    write_gerber(pkg / "board-Edge_Cuts.gm1", "Profile,NP")
    write_gerber(pkg / "board-PTH-drl.gbr", "Plated,1,2,PTH,Drill")
    if include_pos:
        rows = ["Ref,Val,Package,PosX,PosY,Rot,Side"]
        rows += [f'"{ref}","10k","R_0402",1.000000,2.000000,0.000000,top' for ref in pos_refs]
        (pkg / "position.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    if with_manifest:
        write_manifest(pkg)
    return pkg


class FakeCli:
    """Deterministic stand-in for kicad-cli's export commands."""

    def __init__(
        self,
        *,
        refs=("R1", "R2"),
        fail=(),
        silent=(),
        render_ok=True,
        drill_help=True,
        version="10.0.6",
    ):
        self.refs = list(refs)
        self.fail = set(fail)
        self.silent = set(silent)
        self.render_ok = render_ok
        self.drill_help = drill_help
        self.version = version
        self.calls = []

    def _step(self, args):
        if args == ["--version"]:
            return "version"
        if args[:3] == ["pcb", "export", "drill"] and "--help" in args:
            return "drill_help"
        if args[:3] == ["pcb", "export", "gerbers"]:
            return "gerbers"
        if args[:3] == ["pcb", "export", "drill"]:
            return "drill"
        if args[:3] == ["pcb", "export", "pos"]:
            return "position"
        if args[:3] == ["sch", "export", "bom"]:
            return "bom"
        if args[:2] == ["pcb", "render"]:
            side = args[args.index("--side") + 1]
            return f"render_{side}"
        if args[:3] == ["pcb", "export", "svg"]:
            layers = args[args.index("--layers") + 1]
            side = "bottom" if layers.startswith("B.") else "top"
            return f"svg_{side}"
        if args[:3] == ["pcb", "export", "pdf"]:
            layers = args[args.index("--layers") + 1]
            side = "bottom" if layers.startswith("B.") else "top"
            return f"pdf_{side}"
        return "unknown"

    def __call__(self, args):
        args = list(args)
        self.calls.append(args)
        step = self._step(args)
        base = step.split("_")[0]
        if step in self.fail or base in self.fail:
            return {
                "success": False,
                "returncode": 1,
                "stdout": "",
                "stderr": f"simulated failure: {step}",
            }
        if step in self.silent or base in self.silent:
            return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}
        if step == "version":
            return {
                "success": True,
                "returncode": 0,
                "stdout": f"{self.version}\n",
                "stderr": "",
            }
        if step == "drill_help":
            text = (
                "--generate-map --map-format MAP_FORMAT"
                if self.drill_help
                else "Usage: export drill [--output OUTPUT_DIR] [--format FORMAT]"
            )
            return {"success": True, "returncode": 0, "stdout": text, "stderr": ""}
        if step == "gerbers":
            out = Path(args[args.index("-o") + 1])
            out.mkdir(parents=True, exist_ok=True)
            entries = {
                "board-F_Cu.gtl": "Copper,L1,Top",
                "board-B_Cu.gbl": "Copper,L2,Bot",
                "board-F_Mask.gts": "Soldermask,Top",
                "board-B_Mask.gbs": "Soldermask,Bot",
                "board-F_Silkscreen.gto": "Legend,Top",
                "board-B_Silkscreen.gbo": "Legend,Bot",
                "board-Edge_Cuts.gm1": "Profile,NP",
            }
            for name, ff in entries.items():
                write_gerber(out / name, ff)
        elif step == "drill":
            out = Path(args[args.index("-o") + 1])
            out.mkdir(parents=True, exist_ok=True)
            write_gerber(out / "board-PTH-drl.gbr", "Plated,1,2,PTH,Drill")
            if "--generate-map" in args:
                write_gerber(out / "board-PTH-drl_map.gbr", "Drillmap")
        elif step == "position":
            target = Path(args[args.index("-o") + 1])
            rows = ["Ref,Val,Package,PosX,PosY,Rot,Side"]
            rows += [
                f'"{ref}","10k","R_0402",1.000000,2.000000,0.000000,top'
                for ref in self.refs
            ]
            target.write_text("\n".join(rows) + "\n", encoding="utf-8")
        elif step == "bom":
            target = Path(args[args.index("-o") + 1])
            target.write_text(
                '"Refs","Value","Footprint","Qty","DNP"\n"R1","10k","R_0402","1",""\n',
                encoding="utf-8",
            )
        elif step.startswith("render_"):
            if not self.render_ok:
                return {
                    "success": False,
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "3D render unavailable",
                }
            target = Path(args[args.index("-o") + 1])
            target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 128)
        elif step.startswith("svg_"):
            target = Path(args[args.index("-o") + 1])
            target.write_text(
                '<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg">'
                + "<!-- padding -->" * 10
                + "</svg>\n",
                encoding="utf-8",
            )
        elif step.startswith("pdf_"):
            target = Path(args[args.index("-o") + 1])
            target.write_bytes(b"%PDF-1.4\n" + b"0" * 128)
        return {"success": True, "returncode": 0, "stdout": "", "stderr": ""}


# ---------------------------------------------------------------------------
# export_fab_bundle
# ---------------------------------------------------------------------------


def test_export_fab_bundle_happy_path_manifest_notes_and_zip(tmp_path):
    board = write_board(tmp_path)
    sch = write_schematic(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli()
    result = m.export_fab_bundle(
        board,
        out,
        schematic_path=sch,
        include_assembly_drawings=True,
        include_bom=True,
        zip_bundle=True,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )

    assert result["success"] is True
    assert result["complete"] is True
    assert result["failed_steps"] == []
    assert result["outputDir"] == str(out)
    assert Path(result["manifestPath"]) == out / "manifest.json"
    by_path = {f["path"]: f for f in result["files"]}
    for expected in (
        "position.csv",
        "bom.csv",
        "fab_notes.txt",
        "assembly_top.png",
        "assembly_bottom.png",
        "board-F_Cu.gtl",
        "board-Edge_Cuts.gm1",
    ):
        assert expected in by_path, expected
    for rec in result["files"]:
        target = out / rec["path"]
        assert target.stat().st_size == rec["bytes"]
        assert sha256(target) == rec["sha256"]

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["board"]["sha256"] == sha256(board)
    assert manifest["schematic"]["sha256"] == sha256(sch)
    assert manifest["kicad_cli_version"] == "10.0.6"
    assert manifest["failed_steps"] == []
    manifest_paths = {f["path"]: f for f in manifest["files"]}
    assert "fab_notes.txt" in manifest_paths
    assert "manifest.json" not in manifest_paths
    assert "fab_bundle.zip" not in manifest_paths
    assert manifest_paths["bom.csv"]["sha256"] == sha256(out / "bom.csv")

    notes = (out / "fab_notes.txt").read_text(encoding="utf-8")
    assert str(board) in notes and "10.0.6" in notes
    assert "Nothing was uploaded" in notes
    assert "review" in notes.lower()
    assert "--generate-map --map-format gerberx2" in notes

    assert result["zip"]["path"] == str(out / "fab_bundle.zip")
    zip_path = Path(result["zip"]["path"])
    assert result["zip"]["sha256"] == sha256(zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "fab_notes.txt" in names
        assert "bom.csv" in names
        assert "assembly_top.png" in names
        assert "fab_bundle.zip" not in names
        assert json.loads(zf.read("manifest.json"))["board"]["sha256"] == sha256(board)

    # CLI flags: drill map passed, Gerber X2 default not disabled, pos mm/both, BOM CSV.
    calls = fake.calls
    drill_call = next(c for c in calls if c[:3] == ["pcb", "export", "drill"])
    assert "--format" in drill_call and drill_call[drill_call.index("--format") + 1] == "gerber"
    assert "--generate-map" in drill_call
    assert "--map-format" in drill_call
    gerber_call = next(c for c in calls if c[:3] == ["pcb", "export", "gerbers"])
    assert "--no-x2" not in gerber_call
    pos_call = next(c for c in calls if c[:3] == ["pcb", "export", "pos"])
    assert pos_call[pos_call.index("--units") + 1] == "mm"
    assert pos_call[pos_call.index("--side") + 1] == "both"
    bom_call = next(c for c in calls if c[:3] == ["sch", "export", "bom"])
    assert bom_call[bom_call.index("--format-preset") + 1] == "CSV"
    assert "--exclude-dnp" in bom_call


def test_export_fab_bundle_render_fallback_to_svg(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli(render_ok=False)
    result = m.export_fab_bundle(
        board,
        out,
        include_bom=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert result["success"] is True
    assert (out / "assembly_top.svg").is_file()
    assert (out / "assembly_bottom.svg").is_file()
    assert not (out / "assembly_top.png").exists()
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["assembly_top"]["method"] == "svg_fallback"
    assert steps["assembly_bottom"]["method"] == "svg_fallback"
    assert "args" in steps["assembly_top"]["render_attempt"]
    assert steps["assembly_top"]["render_attempt"]["returncode"] == 1
    svg_bottom = steps["assembly_bottom"]["args"]
    assert "--mirror" in svg_bottom
    assert "--exclude-drawing-sheet" in svg_bottom
    assert any("B.SilkS" in a for a in svg_bottom)


def test_export_fab_bundle_skips_bom_assembly_and_zip(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli()
    result = m.export_fab_bundle(
        board,
        out,
        schematic_path=None,
        include_assembly_drawings=False,
        include_bom=True,
        zip_bundle=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert result["success"] is True
    assert "zip" not in result
    assert not (out / "bom.csv").exists()
    assert not (out / "assembly_top.png").exists()
    assert not (out / "fab_bundle.zip").exists()
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["bom"]["skipped"] is True
    assert steps["assembly_drawings"]["skipped"] is True
    assert not any(c[:3] == ["sch", "export", "bom"] for c in fake.calls)


def test_export_fab_bundle_refuses_nonempty_dir_unless_force(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "fab"
    out.mkdir()
    (out / "stale.txt").write_text("stale", encoding="utf-8")
    fake = FakeCli()
    refused = m.export_fab_bundle(
        board,
        out,
        include_assembly_drawings=False,
        include_bom=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert refused["success"] is False
    assert "not empty" in refused["message"].lower()
    assert fake.calls == []

    forced = m.export_fab_bundle(
        board,
        out,
        include_assembly_drawings=False,
        include_bom=False,
        zip_bundle=False,
        force=True,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert forced["success"] is True
    assert (out / "manifest.json").is_file()
    assert (out / "position.csv").is_file()


def test_export_fab_bundle_fails_on_required_and_optional_step_failure(tmp_path):
    board = write_board(tmp_path)
    sch = write_schematic(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli(fail={"gerbers"})
    result = m.export_fab_bundle(
        board,
        out,
        schematic_path=sch,
        include_assembly_drawings=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert result["success"] is False
    assert result["complete"] is False
    failed = {f["step"]: f for f in result["failed_steps"]}
    assert "gerbers" in failed
    assert failed["gerbers"]["required"] is True
    assert failed["gerbers"]["returncode"] == 1
    assert "gerbers" in result["message"]
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["failed_steps"]

    # An optional step (BOM) failing still fails the requested run but is marked optional.
    out2 = tmp_path / "fab2"
    fake2 = FakeCli(fail={"bom"})
    result2 = m.export_fab_bundle(
        board,
        out2,
        schematic_path=sch,
        include_assembly_drawings=False,
        zip_bundle=False,
        run_cli=fake2,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert result2["success"] is False
    failed2 = {f["step"]: f for f in result2["failed_steps"]}
    assert "bom" in failed2
    assert failed2["bom"]["required"] is False
    assert failed2["bom"]["optional"] is True


def test_export_fab_bundle_zero_output_from_cli_is_a_failure(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli(silent={"drill"})
    result = m.export_fab_bundle(
        board,
        out,
        include_assembly_drawings=False,
        include_bom=False,
        zip_bundle=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert result["success"] is False
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["drill"]["success"] is False
    assert "no new or changed files" in steps["drill"]["reason"]


def test_export_fab_bundle_drill_map_not_passed_when_unsupported(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli()
    result = m.export_fab_bundle(
        board,
        out,
        include_assembly_drawings=False,
        include_bom=False,
        zip_bundle=False,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=False,
    )
    assert result["success"] is True
    drill_call = next(c for c in fake.calls if c[:3] == ["pcb", "export", "drill"])
    assert "--generate-map" not in drill_call
    assert "--map-format" not in drill_call
    notes = (out / "fab_notes.txt").read_text(encoding="utf-8")
    assert "not passed" in notes


def test_detect_drill_map_support_and_get_cli_version():
    assert m.detect_drill_map_support(FakeCli(drill_help=True)) is True
    assert m.detect_drill_map_support(FakeCli(drill_help=False)) is False
    assert m.get_cli_version(FakeCli(version="9.9.9")) == "9.9.9"
    empty = lambda args: {"success": False, "stdout": "", "stderr": ""}
    assert m.get_cli_version(empty) == "unknown"


# ---------------------------------------------------------------------------
# export_assembly_drawings
# ---------------------------------------------------------------------------


def test_export_assembly_drawings_svg_default_top_bottom(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "drawings"
    fake = FakeCli()
    result = m.export_assembly_drawings(
        board, out, run_cli=fake, cli_version="10.0.6"
    )
    assert result["success"] is True
    assert result["format"] == "svg"
    assert result["sides"] == ["top", "bottom"]
    files = {f["path"]: f for f in result["files"]}
    assert set(files) == {"assembly_top.svg", "assembly_bottom.svg"}
    assert (out / "assembly_top.svg").stat().st_size > 0
    assert files["assembly_top.svg"]["sha256"] == sha256(out / "assembly_top.svg")
    cmds = {c["side"]: c["args"] for c in result["commands"]}
    assert "--mode-single" in cmds["top"]
    assert "--exclude-drawing-sheet" in cmds["top"]
    layers_top = cmds["top"][cmds["top"].index("--layers") + 1]
    layers_bottom = cmds["bottom"][cmds["bottom"].index("--layers") + 1]
    assert "F.SilkS" in layers_top and "Edge.Cuts" in layers_top
    assert "B.SilkS" in layers_bottom and "Edge.Cuts" in layers_bottom
    assert "--mirror" not in cmds["top"]
    assert "--mirror" in cmds["bottom"]
    assert "not a BOM-driven" in result["coverage"]["note"]


def test_export_assembly_drawings_pdf_single_side(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "drawings"
    fake = FakeCli()
    result = m.export_assembly_drawings(
        board,
        out,
        sides=["top"],
        fmt="pdf",
        run_cli=fake,
        cli_version="10.0.6",
    )
    assert result["success"] is True
    assert [f["path"] for f in result["files"]] == ["assembly_top.pdf"]
    assert not (out / "assembly_bottom.pdf").exists()
    args = result["commands"][0]["args"]
    assert "--mode-single" in args
    assert "--exclude-drawing-sheet" not in args
    assert set(result["coverage"]["layers"]) == {"top"}


def test_export_assembly_drawings_refuses_nonempty_and_validates_params(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "drawings"
    out.mkdir()
    (out / "keep.txt").write_text("x", encoding="utf-8")
    fake = FakeCli()
    refused = m.export_assembly_drawings(
        board, out, run_cli=fake, cli_version="10.0.6"
    )
    assert refused["success"] is False
    assert "not empty" in refused["message"].lower()
    forced = m.export_assembly_drawings(
        board,
        out,
        sides=["top"],
        force=True,
        run_cli=fake,
        cli_version="10.0.6",
    )
    assert forced["success"] is True
    assert (out / "assembly_top.svg").is_file()

    bad_side = m.export_assembly_drawings(
        board, tmp_path / "d2", sides=["left"], run_cli=fake, cli_version="10.0.6"
    )
    assert bad_side["success"] is False
    bad_fmt = m.export_assembly_drawings(
        board, tmp_path / "d3", fmt="png", run_cli=fake, cli_version="10.0.6"
    )
    assert bad_fmt["success"] is False


def test_export_assembly_drawings_missing_output_fails(tmp_path):
    board = write_board(tmp_path)
    out = tmp_path / "drawings"
    fake = FakeCli(silent={"svg"})
    result = m.export_assembly_drawings(
        board, out, sides=["top", "bottom"], run_cli=fake, cli_version="10.0.6"
    )
    assert result["success"] is False
    assert set(result["failed_steps"]) == {"top", "bottom"}
    assert all("not created" in f["reason"] for f in result["failed"])


# ---------------------------------------------------------------------------
# verify_fab_package
# ---------------------------------------------------------------------------


def test_verify_fab_package_pass_and_read_only(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    pkg = standard_package(tmp_path, pos_refs=("R1", "R2"))
    before = {
        p.relative_to(pkg).as_posix(): sha256(p) for p in pkg.rglob("*") if p.is_file()
    }
    result = m.verify_fab_package(pkg, board_path=board)
    after = {
        p.relative_to(pkg).as_posix(): sha256(p) for p in pkg.rglob("*") if p.is_file()
    }
    assert result["success"] is True
    assert result["verdict"] == "PASS"
    assert result["issues"] == []
    assert before == after  # never writes to packageDir
    cov = result["coverage"]
    assert "scope" in cov and "limits" in cov
    assert cov["manifest"] == "verified"
    assert cov["position_ref_compare"]["status"] == "ran"
    assert cov["position_ref_compare"]["missing"] == []
    assert cov["position_ref_compare"]["extra"] == []
    assert cov["board"]["copper_layers"] == ["F.Cu", "B.Cu"]
    assert "PASS" in result["summary"]


def test_export_then_verify_roundtrip_passes(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    sch = write_schematic(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli(refs=("R1", "R2"))
    exported = m.export_fab_bundle(
        board,
        out,
        schematic_path=sch,
        run_cli=fake,
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    assert exported["success"] is True
    verified = m.verify_fab_package(out, board_path=board, schematic_path=sch)
    assert verified["verdict"] == "PASS", verified["issues"]
    assert verified["coverage"]["schematic"]["sha256"] == sha256(sch)


@pytest.mark.parametrize("changed", ["board", "schematic"])
def test_verify_fab_package_notices_a_later_change_of_the_design(tmp_path, changed):
    """Every file is intact, but it shows the design as it was before the change."""
    sources = {
        "board": write_board(tmp_path, refs=("R1", "R2")),
        "schematic": write_schematic(tmp_path),
    }
    out = tmp_path / "fab"
    m.export_fab_bundle(
        sources["board"],
        out,
        schematic_path=sources["schematic"],
        run_cli=FakeCli(refs=("R1", "R2")),
        cli_version="10.0.6",
        drill_map_supported=True,
    )
    sources[changed].write_text(sources[changed].read_text() + "\n", encoding="utf-8")

    result = m.verify_fab_package(
        out, board_path=sources["board"], schematic_path=sources["schematic"]
    )

    assert result["verdict"] == "REVIEW"
    assert [i["code"] for i in result["issues"]] == [f"{changed}_changed_since_export"]
    assert "export" in result["issues"][0]["message"].lower()


def test_verify_fab_package_says_when_the_manifest_names_no_source(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    result = m.verify_fab_package(standard_package(tmp_path), board_path=board)
    assert result["verdict"] == "PASS"
    assert result["coverage"]["exported_from"] == {"board": "not recorded"}


def test_verify_fab_package_review_for_missing_optional_classes(tmp_path):
    pkg = tmp_path / "partial"
    pkg.mkdir()
    write_gerber(pkg / "board-F_Cu.gtl", "Copper,L1,Top")
    write_gerber(pkg / "board-B_Cu.gbl", "Copper,L2,Bot")
    write_gerber(pkg / "board-Edge_Cuts.gm1", "Profile,NP")
    write_gerber(pkg / "board-PTH-drl.gbr", "Plated,1,2,PTH,Drill")
    result = m.verify_fab_package(pkg)
    assert result["success"] is True
    assert result["verdict"] == "REVIEW"
    codes = {i["code"] for i in result["issues"]}
    assert {"missing_mask", "missing_silkscreen", "missing_position", "manifest_missing"} <= codes
    assert not any(i["severity"] == "error" for i in result["issues"])


def test_verify_fab_package_fail_for_missing_core_classes(tmp_path):
    pkg = tmp_path / "core"
    pkg.mkdir()
    write_gerber(pkg / "board-F_Cu.gtl", "Copper,L1,Top")
    result = m.verify_fab_package(pkg)
    assert result["verdict"] == "FAIL"
    codes = {i["code"] for i in result["issues"]}
    assert {"missing_edge_cuts", "missing_drill"} <= codes
    assert any(i["severity"] == "error" for i in result["issues"])

    pkg2 = tmp_path / "no_cu"
    pkg2.mkdir()
    write_gerber(pkg2 / "board-Edge_Cuts.gm1", "Profile,NP")
    write_gerber(pkg2 / "board-PTH-drl.gbr", "Plated,1,2,PTH,Drill")
    result2 = m.verify_fab_package(pkg2)
    assert result2["verdict"] == "FAIL"
    assert any(i["code"] == "missing_copper" for i in result2["issues"])


def test_verify_fab_package_fail_for_missing_board_copper_layer(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    pkg = standard_package(tmp_path, with_manifest=False)
    (pkg / "board-B_Cu.gbl").unlink()
    write_manifest(pkg)
    result = m.verify_fab_package(pkg, board_path=board)
    assert result["verdict"] == "FAIL"
    issue = next(i for i in result["issues"] if i["code"] == "missing_copper_layers")
    assert "B.Cu" in issue["message"]


def test_verify_fab_package_manifest_tamper_missing_and_unlisted(tmp_path):
    board = write_board(tmp_path)
    pkg = standard_package(tmp_path, name="tamper")
    # Tamper after manifest creation -> hash mismatch.
    with (pkg / "position.csv").open("a", encoding="utf-8") as fh:
        fh.write('"R9","x","y",0,0,0,top\n')
    result = m.verify_fab_package(pkg, board_path=board)
    assert result["verdict"] == "FAIL"
    assert any(i["code"] == "manifest_hash_mismatch" for i in result["issues"])

    # Missing manifest-listed file -> error.
    pkg2 = standard_package(tmp_path, name="missing")
    (pkg2 / "board-Edge_Cuts.gm1").unlink()
    result2 = m.verify_fab_package(pkg2)
    assert result2["verdict"] == "FAIL"
    codes2 = {i["code"] for i in result2["issues"]}
    assert "manifest_missing_file" in codes2
    assert "missing_edge_cuts" in codes2

    # Extra file not in manifest -> warning REVIEW.
    pkg3 = standard_package(tmp_path, name="extra")
    (pkg3 / "notes.txt").write_text("extra", encoding="utf-8")
    result3 = m.verify_fab_package(pkg3, board_path=board)
    assert result3["verdict"] == "REVIEW"
    assert any(i["code"] == "unlisted_files" for i in result3["issues"])
    assert not any(i["severity"] == "error" for i in result3["issues"])

    # Corrupt manifest JSON -> FAIL.
    pkg4 = standard_package(tmp_path, name="badjson")
    (pkg4 / "manifest.json").write_text("{not json", encoding="utf-8")
    result4 = m.verify_fab_package(pkg4)
    assert result4["verdict"] == "FAIL"
    assert any(i["code"] == "manifest_invalid" for i in result4["issues"])


def test_verify_fab_package_manifest_absent_warns(tmp_path):
    pkg = standard_package(tmp_path, with_manifest=False)
    (pkg / "manifest.json").unlink(missing_ok=True)
    result = m.verify_fab_package(pkg)
    assert result["verdict"] == "REVIEW"
    assert result["coverage"]["manifest"] == "missing"
    assert any(i["code"] == "manifest_missing" and i["severity"] == "warning" for i in result["issues"])


def test_verify_fab_package_incomplete_when_ref_comparison_cannot_run(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    # All classes except position/CPL -> requested comparison cannot run.
    pkg = standard_package(tmp_path, name="nopos", include_pos=False, with_manifest=True)
    result = m.verify_fab_package(pkg, board_path=board)
    assert result["verdict"] == "INCOMPLETE"
    assert result["coverage"]["position_ref_compare"]["status"] == "not_run"
    assert result["coverage"]["incomplete_reasons"]

    # Position file present but without a reference column.
    pkg2 = standard_package(tmp_path, name="badpos", include_pos=False, with_manifest=False)
    (pkg2 / "position.csv").write_text("Foo,Bar\n1,2\n", encoding="utf-8")
    write_manifest(pkg2)
    result2 = m.verify_fab_package(pkg2, board_path=board)
    assert result2["verdict"] == "INCOMPLETE"
    assert result2["coverage"]["position_ref_compare"]["status"] == "not_run"
    assert "reference" in result2["coverage"]["position_ref_compare"]["reason"]

    # Unreadable boardPath -> comparison cannot run.
    pkg3 = standard_package(tmp_path, name="noboard")
    result3 = m.verify_fab_package(pkg3, board_path=tmp_path / "missing.kicad_pcb")
    assert result3["verdict"] == "INCOMPLETE"
    assert any(i["code"] == "board_unreadable" for i in result3["issues"])

    # Unreadable schematicPath is reported as incomplete too.
    pkg4 = standard_package(tmp_path, name="nosch", with_manifest=True)
    result4 = m.verify_fab_package(
        pkg4, schematic_path=tmp_path / "missing.kicad_sch"
    )
    assert result4["verdict"] == "INCOMPLETE"
    assert any(i["code"] == "schematic_unreadable" for i in result4["issues"])


def test_verify_fab_package_cpl_reference_comparison(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2"))
    pkg = standard_package(tmp_path, name="mismatch", pos_refs=("R1", "R3"))
    result = m.verify_fab_package(pkg, board_path=board)
    assert result["verdict"] == "REVIEW"
    assert not any(i["severity"] == "error" for i in result["issues"])
    issue = next(i for i in result["issues"] if i["code"] == "position_ref_mismatch")
    assert issue["missing"] == ["R2"]
    assert issue["extra"] == ["R3"]
    cmp = result["coverage"]["position_ref_compare"]
    assert cmp["missing"] == ["R2"] and cmp["extra"] == ["R3"]
    assert cmp["missing_count"] == 1 and cmp["extra_count"] == 1


def flag_footprint(board, ref, attributes):
    """Give one footprint of ``write_board`` its fabrication attributes."""
    text = board.read_text(encoding="utf-8")
    name = f'(property "Reference" "{ref}"'
    assert text.count(name) == 1
    board.write_text(text.replace(name, f"(attr {attributes}) {name}"), encoding="utf-8")


def test_verify_fab_package_does_not_miss_what_the_board_leaves_out(tmp_path):
    board = write_board(tmp_path, refs=("R1", "R2", "C3", "H1", "TP1"))
    flag_footprint(board, "C3", "smd dnp")
    flag_footprint(board, "H1", "exclude_from_pos_files exclude_from_bom")
    pkg = standard_package(tmp_path, pos_refs=("R1", "R2"))
    result = m.verify_fab_package(pkg, board_path=board)
    # TP1 carries no such flag, so nobody decided to leave it out.
    issue = next(i for i in result["issues"] if i["code"] == "position_ref_mismatch")
    assert issue["missing"] == ["TP1"]
    assert result["coverage"]["board"]["footprints"] == 5


@pytest.mark.parametrize("attributes", ["smd dnp", "smd exclude_from_bom"])
def test_verify_fab_package_a_flagged_part_may_be_in_the_position_file(tmp_path, attributes):
    # KiCad's own position file lists such parts, JLCPCB's list does not.
    board = write_board(tmp_path, refs=("R1", "R2", "C3"))
    flag_footprint(board, "C3", attributes)
    with_it = standard_package(tmp_path, "with", pos_refs=("R1", "R2", "C3"))
    without = standard_package(tmp_path, "without", pos_refs=("R1", "R2"))
    assert m.verify_fab_package(with_it, board_path=board)["verdict"] == "PASS"
    assert m.verify_fab_package(without, board_path=board)["verdict"] == "PASS"


NO_HOLES = "M48\n; DRILL file KiCad 10.0.6\nFMAT,2\nMETRIC\n%\nG90\nG05\nM30\n"


@pytest.mark.parametrize(
    "drill_file, hole, codes",
    [
        # KiCad writes both files, also when the board has no such holes.
        ("board-NPTH.drl", "", set()),
        ("board-PTH.drl", '(pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1))', set()),
        (
            "board-NPTH.drl",
            '(pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1))',
            {"drill_missing_tools", "drill_missing_coordinates"},
        ),
        (
            "board-PTH.drl",
            '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 1))',
            {"drill_missing_tools", "drill_missing_coordinates"},
        ),
        (
            "board.drl",
            '(pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1))',
            {"drill_missing_tools", "drill_missing_coordinates"},
        ),
    ],
)
def test_verify_fab_package_an_empty_drill_file_must_match_the_board(
    tmp_path, drill_file, hole, codes
):
    board = write_board(tmp_path)
    text = board.read_text(encoding="utf-8")
    board.write_text(text.replace('(property "Value" "10k"', hole + ' (property "Value" "10k"', 1))
    pkg = standard_package(tmp_path, with_manifest=False)
    (pkg / drill_file).write_text(NO_HOLES, encoding="utf-8")
    write_manifest(pkg)
    result = m.verify_fab_package(pkg, board_path=board)
    assert {i["code"] for i in result["issues"]} == codes
    assert result["verdict"] == ("FAIL" if codes else "PASS")


def test_verify_fab_package_counts_vias_as_plated_holes(tmp_path):
    board = write_board(tmp_path)
    text = board.read_text(encoding="utf-8").rstrip()[:-1]
    via = '(via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")))'
    board.write_text(text + via, encoding="utf-8")
    pkg = standard_package(tmp_path, with_manifest=False)
    (pkg / "board-PTH.drl").write_text(NO_HOLES, encoding="utf-8")
    write_manifest(pkg)
    assert m.verify_fab_package(pkg, board_path=board)["verdict"] == "FAIL"


def test_verify_fab_package_an_empty_drill_file_without_a_board_needs_a_look(tmp_path):
    pkg = standard_package(tmp_path, with_manifest=False)
    (pkg / "board-NPTH.drl").write_text(NO_HOLES, encoding="utf-8")
    write_manifest(pkg)
    result = m.verify_fab_package(pkg)
    assert [(i["severity"], i["code"]) for i in result["issues"]] == [
        ("warning", "drill_without_holes")
    ]


def test_verify_fab_package_gerber_header_sanity(tmp_path):
    board = write_board(tmp_path)
    pkg = standard_package(tmp_path, name="badgerber")
    (pkg / "board-F_Cu.gtl").write_text("G04 no header*\n" + "X" * 100, encoding="utf-8")
    write_manifest(pkg)
    result = m.verify_fab_package(pkg, board_path=board)
    assert result["verdict"] == "FAIL"
    bad = [i for i in result["issues"] if i.get("file") == "board-F_Cu.gtl"]
    codes = {i["code"] for i in bad}
    assert {"gerber_missing_format_spec", "gerber_missing_units"} <= codes

    pkg2 = standard_package(tmp_path, name="tiny")
    (pkg2 / "board-F_Cu.gtl").write_text("tiny", encoding="utf-8")
    write_manifest(pkg2)
    result2 = m.verify_fab_package(pkg2, board_path=board)
    assert result2["verdict"] == "FAIL"
    assert any(i["code"] == "gerber_too_small" for i in result2["issues"])


def test_verify_fab_package_excellon_drill_sanity(tmp_path):
    board = write_board(tmp_path)
    pkg = standard_package(tmp_path, name="excellon")
    (pkg / "board-PTH-drl.gbr").unlink()
    (pkg / "board.drl").write_text(
        "M48\n;FILE_FORMAT=3:3\nT1C0.800\n%\nG90\nT1\nX010000Y020000\nM30\n",
        encoding="utf-8",
    )
    write_manifest(pkg)
    good = m.verify_fab_package(pkg, board_path=board)
    assert good["verdict"] == "PASS", good["issues"]
    drill_info = next(f for f in good["files"] if f["path"] == "board.drl")
    assert drill_info["class"] == "drill" and drill_info["format"] == "excellon"

    pkg2 = standard_package(tmp_path, name="baddrill")
    (pkg2 / "board-PTH-drl.gbr").unlink()
    (pkg2 / "board.drl").write_text("M48\nT1C0.800\n%\nM30\n", encoding="utf-8")
    write_manifest(pkg2)
    bad = m.verify_fab_package(pkg2, board_path=board)
    assert bad["verdict"] == "FAIL"
    assert any(i["code"] == "drill_missing_coordinates" for i in bad["issues"])

    pkg3 = standard_package(tmp_path, name="baddrill2")
    (pkg3 / "board-PTH-drl.gbr").unlink()
    (pkg3 / "board.drl").write_text("M48\n%\nX1Y1\nM30\n", encoding="utf-8")
    write_manifest(pkg3)
    bad2 = m.verify_fab_package(pkg3, board_path=board)
    assert bad2["verdict"] == "FAIL"
    assert any(i["code"] == "drill_missing_tools" for i in bad2["issues"])


def test_verify_fab_package_missing_dir(tmp_path):
    result = m.verify_fab_package(tmp_path / "does-not-exist")
    assert result["success"] is False
    assert "not found" in result["message"].lower()


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


class _HandlerHost(mh.ManufacturingHandlersMixin):
    pass


def test_handlers_parse_params_and_use_injected_cli(tmp_path, monkeypatch):
    board = write_board(tmp_path)
    sch = write_schematic(tmp_path)
    out = tmp_path / "fab"
    fake = FakeCli()
    monkeypatch.setattr(mh, "_run_cli", fake)
    host = _HandlerHost()
    result = host._handle_export_fab_bundle(
        {
            "boardPath": str(board),
            "outputDir": str(out),
            "schematicPath": str(sch),
            "includeAssemblyDrawings": False,
            "includeBom": True,
            "zip": False,
            "force": False,
        }
    )
    assert result["success"] is True
    assert (out / "bom.csv").is_file()
    assert not (out / "assembly_top.png").exists()
    assert "zip" not in result

    drawings = tmp_path / "drawings"
    result2 = host._handle_export_assembly_drawings(
        {
            "boardPath": str(board),
            "outputDir": str(drawings),
            "sides": ["bottom"],
            "format": "pdf",
            "force": False,
        }
    )
    assert result2["success"] is True
    assert (drawings / "assembly_bottom.pdf").is_file()
    assert result2["commands"][0]["args"][0:3] == ["pcb", "export", "pdf"]

    pkg = standard_package(tmp_path, name="verify_pkg")
    result3 = host._handle_verify_fab_package(
        {
            "packageDir": str(pkg),
            "boardPath": str(board),
            "schematicPath": str(sch),
        }
    )
    assert result3["success"] is True
    assert result3["verdict"] == "PASS"


# ---------------------------------------------------------------------------
# Optional real kicad-cli probe
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_real_kicad_cli_version_when_available():
    from utils.kicad_cli import resolve_kicad_cli

    cli = resolve_kicad_cli()
    if not cli:
        pytest.skip("kicad-cli is not installed")

    def run(args):
        proc = subprocess.run(
            [cli, *args], capture_output=True, text=True, timeout=30
        )
        return {
            "success": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    version = m.get_cli_version(run)
    assert version != "unknown"
    assert re.search(r"\d+\.\d+", version)
    assert m.detect_drill_map_support(run) in (True, False)
