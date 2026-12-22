"""autoroute and check_freerouting with a native Freerouting program (no Java)."""

import subprocess
from pathlib import Path

import commands.freerouting as fr
import pytest
from commands.board_check import connection_text, drc_line, summarize


@pytest.fixture
def bare(monkeypatch, tmp_path):
    """No router anywhere: empty PATH and home, no variables, no default jar."""
    for var in ("FREEROUTING_CLI", "FREEROUTING_JAR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(fr, "DEFAULT_FREEROUTING_JAR", str(tmp_path / "home" / "fr.jar"))
    return tmp_path


def _program(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return str(path)


def test_found_in_local_bin_on_path_and_by_variable(bare, monkeypatch):
    local = _program(bare / "home" / ".local" / "bin" / "freerouting-cli")
    assert fr._choose_router(None) == local
    on_path = _program(bare / "nowhere" / "freerouting")
    assert fr._choose_router(None) == on_path
    named = _program(bare / "opt" / "router")
    monkeypatch.setenv("FREEROUTING_CLI", named)
    assert fr._choose_router(None) == named


def test_named_jar_keeps_priority(bare, monkeypatch):
    _program(bare / "nowhere" / "freerouting")
    jar = bare / "mine.jar"
    jar.write_bytes(b"PK\x03\x04")
    assert fr._choose_router(str(jar)) == str(jar)
    monkeypatch.setenv("FREEROUTING_JAR", str(jar))
    monkeypatch.setattr(fr, "DEFAULT_FREEROUTING_JAR", str(jar))
    monkeypatch.setenv("FREEROUTING_CLI", _program(bare / "opt" / "router"))
    assert fr._choose_router(None) == str(jar)


def test_an_executable_jar_is_not_native(bare):
    jar = bare / "router"
    jar.write_bytes(b"PK\x03\x04rest")
    jar.chmod(0o755)
    assert not fr._is_native_router(str(jar))


def test_command_passes_every_option(bare):
    exe = _program(bare / "freerouting")
    cmd = fr._build_freerouting_cmd(
        exe,
        "/w/b.dsn",
        "/w/b.ses",
        7,
        False,
        single_thread=True,
        rules_path="/w/b.rules",
        design_files=["/w/b.kicad_pro"],
        job_timeout=90,
        router_args=["--router.x=1"],
    )
    assert cmd[:6] == [exe, "-de", "/w/b.dsn", "/w/b.kicad_pro", "-do", "/w/b.ses"]
    assert cmd[-6:] == [
        "-mt",
        "1",
        "-dr",
        "/w/b.rules",
        "--router.job_timeout=00:01:30",
        "--router.x=1",
    ]


def test_check_names_the_program_or_what_is_missing(bare, monkeypatch):
    monkeypatch.setattr(fr, "_docker_available", lambda: False)
    commands = fr.FreeroutingCommands()
    missing = commands.check_freerouting({})
    assert missing["ready"] is False
    assert "NOT ready" in missing["message"] and "FREEROUTING_CLI" in missing["message"]
    exe = _program(bare / "nowhere" / "freerouting")
    found = commands.check_freerouting({})
    assert found["ready"] and found["execution_mode"] == "native" and exe in found["message"]


def test_drc_summary_names_connections():
    report = {
        "violations": [
            {"type": "clearance", "severity": "error"},
            {"type": "clearance", "severity": "error"},
            {"type": "silk_overlap", "severity": "warning"},
        ],
        "unconnected_items": [
            {
                "items": [
                    {"description": "Pad 13 [/usb/D-] of U1 on F.Cu", "pos": {"x": 1, "y": 2}},
                    {"description": "Track [/usb/D-] on F.Cu, length 1 mm", "pos": {"x": 3, "y": 4}},
                ]
            }
        ],
    }
    s = summarize(report)
    assert s["unconnected"] == ["U1.13 to track at (3.0, 4.0) D-"]
    assert s["openNets"] == ["/usb/D-"]
    assert drc_line(s) == (
        "DRC: 2 errors (2 clearance), 1 warnings (1 silk_overlap), 1 unconnected"
    )
    assert "not verified: no cli" in drc_line({"notVerified": "no cli"})
    assert connection_text([]) == ""


@pytest.mark.skipif(fr._find_native_router() is None, reason="no native Freerouting installed")
def test_the_installed_program_starts():
    exe = fr._find_native_router()
    proc = subprocess.run([exe, "-help"], capture_output=True, text=True, timeout=30)
    assert "-de" in proc.stdout + proc.stderr
