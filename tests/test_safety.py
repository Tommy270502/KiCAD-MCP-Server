"""Tests for the safety toolbox: project safety policy sidecar, snapshot listing,
undo/restore helpers, session controls and handle_command policy enforcement.
"""

import json
import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "python"))

from commands import safety as s  # noqa: E402
from commands.safety_handlers import SafetyHandlersMixin  # noqa: E402
from kicad_interface import KiCADInterface  # noqa: E402


class _Host(SafetyHandlersMixin):
    """Standalone host so handlers can be called without constructing KiCADInterface."""


def _write_policy(project: Path, **values) -> Path:
    s.policy_path(project).parent.mkdir(parents=True, exist_ok=True)
    s.policy_path(project).write_text(json.dumps(values), encoding="utf-8")
    return s.policy_path(project)


def _snapshot(project: Path, name: str, files=None, mtime=None) -> Path:
    snap = project / "snapshots" / name
    snap.mkdir(parents=True, exist_ok=True)
    for rel, content in (files or {}).items():
        target = snap / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(snap, (mtime, mtime))
    else:
        os.utime(snap, None)
    return snap


# ---------------------------------------------------------------------------
# Policy sidecar
# ---------------------------------------------------------------------------


def test_policy_defaults_when_missing(tmp_path):
    loaded = s.load_policy(tmp_path)
    assert loaded["autoSnapshot"] is False
    assert loaded["blockWritesWhileLocked"] is False
    assert loaded["source"] == str(s.policy_path(tmp_path))
    assert loaded["exists"] is False
    assert loaded["policy_error"] is None


def test_policy_load_overrides_and_ignores_unknown_keys(tmp_path):
    _write_policy(tmp_path, autoSnapshot=True, extra="ignored")
    loaded = s.load_policy(tmp_path)
    assert loaded["autoSnapshot"] is True
    assert loaded["blockWritesWhileLocked"] is False
    assert loaded["policy_error"] is None


def test_policy_malformed_json_returns_defaults_and_error(tmp_path):
    target = s.policy_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("{not json", encoding="utf-8")
    loaded = s.load_policy(tmp_path)
    assert loaded["autoSnapshot"] is False
    assert loaded["blockWritesWhileLocked"] is False
    assert loaded["policy_error"]
    assert loaded["source"] == str(target)

    handler_result = _Host()._handle_get_safety_policy({"projectPath": str(tmp_path)})
    assert handler_result["success"] is True
    assert handler_result["policy_error"]
    assert handler_result["coverage"]


def test_policy_non_object_and_non_bool_values_tolerated(tmp_path):
    target = s.policy_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("[]", encoding="utf-8")
    assert "not a JSON object" in s.load_policy(tmp_path)["policy_error"]

    target.write_text('{"autoSnapshot": "yes", "blockWritesWhileLocked": 1}', encoding="utf-8")
    loaded = s.load_policy(tmp_path)
    assert loaded["autoSnapshot"] is False and loaded["blockWritesWhileLocked"] is False
    assert "must be a boolean" in loaded["policy_error"]


def test_validate_policy_update():
    assert s.validate_policy_update({"autoSnapshot": True}) is None
    assert s.validate_policy_update({"blockWritesWhileLocked": False}) is None
    assert s.validate_policy_update({}) is None
    assert "unknown key: nope" in s.validate_policy_update({"nope": True})
    assert "boolean" in s.validate_policy_update({"autoSnapshot": 1})
    assert "boolean" in s.validate_policy_update({"blockWritesWhileLocked": "true"})
    assert "JSON object" in s.validate_policy_update([])
    assert "JSON object" in s.validate_policy_update(None)


def test_set_safety_policy_merges_and_writes_atomically(tmp_path):
    board = tmp_path / "proj.kicad_pcb"
    sch = tmp_path / "proj.kicad_sch"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    sch.write_text("(kicad_sch)", encoding="utf-8")
    before = {p.name: p.read_text(encoding="utf-8") for p in (board, sch)}

    host = _Host()
    first = host._handle_set_safety_policy(
        {"projectPath": str(tmp_path), "update": {"autoSnapshot": True}}
    )
    assert first["success"] is True
    assert first["policy"] == {"autoSnapshot": True, "blockWritesWhileLocked": False}
    assert first["path"] == str(s.policy_path(tmp_path))

    second = host._handle_set_safety_policy(
        {"projectPath": str(tmp_path), "update": {"blockWritesWhileLocked": True}}
    )
    assert second["policy"] == {"autoSnapshot": True, "blockWritesWhileLocked": True}
    raw = s.policy_path(tmp_path).read_text(encoding="utf-8")
    assert raw == (
        '{\n  "autoSnapshot": true,\n  "blockWritesWhileLocked": true\n}\n'
    )
    assert json.loads(raw) == {"autoSnapshot": True, "blockWritesWhileLocked": True}
    assert {p.name: p.read_text(encoding="utf-8") for p in (board, sch)} == before


def test_set_safety_policy_rejects_bad_inputs_and_preserves_file(tmp_path):
    host = _Host()
    target = s.policy_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text('{"autoSnapshot": false}', encoding="utf-8")

    unknown = host._handle_set_safety_policy(
        {"projectPath": str(tmp_path), "update": {"unknown": True}}
    )
    assert unknown["success"] is False and "unknown key" in unknown["message"]
    non_bool = host._handle_set_safety_policy(
        {"projectPath": str(tmp_path), "update": {"autoSnapshot": "yes"}}
    )
    assert non_bool["success"] is False and "boolean" in non_bool["message"]
    missing_update = host._handle_set_safety_policy({"projectPath": str(tmp_path)})
    assert missing_update["success"] is False
    missing_dir = host._handle_set_safety_policy(
        {"projectPath": str(tmp_path / "nope"), "update": {"autoSnapshot": True}}
    )
    assert missing_dir["success"] is False and "not found" in missing_dir["message"]
    assert target.read_text(encoding="utf-8") == '{"autoSnapshot": false}'


def test_set_safety_policy_recovers_from_malformed_sidecar(tmp_path):
    target = s.policy_path(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("{broken", encoding="utf-8")
    result = _Host()._handle_set_safety_policy(
        {"projectPath": str(tmp_path), "update": {"blockWritesWhileLocked": True}}
    )
    assert result["success"] is True
    assert result["policy"] == {"autoSnapshot": False, "blockWritesWhileLocked": True}
    assert s.load_policy(tmp_path)["policy_error"] is None


# ---------------------------------------------------------------------------
# Snapshot listing
# ---------------------------------------------------------------------------


def test_list_snapshots_sorts_limits_and_flags(tmp_path):
    base = tmp_path
    old = _snapshot(
        base,
        "proj_snapshot_a_20260101",
        {"proj.kicad_pcb": "old", "sub/notes.txt": "note"},
        mtime=1_700_000_000,
    )
    auto = _snapshot(
        base,
        "proj_snapshot_auto_before_move_component_20260102",
        {"proj.kicad_pcb": "auto"},
        mtime=1_700_000_200,
    )
    new = _snapshot(
        base,
        "proj_snapshot_b_20260103",
        {"proj.kicad_pcb": "new"},
        mtime=1_700_000_100,
    )

    result = s.list_snapshots(tmp_path, limit=2)
    assert result["success"] is True
    assert result["total"] == 3
    assert result["count"] == 2
    names = [item["name"] for item in result["snapshots"]]
    assert names == [auto.name, new.name]
    assert [item["path"] for item in result["snapshots"]] == [str(auto), str(new)]
    assert result["snapshots"][0]["autogenerated"] is True
    assert result["snapshots"][1]["autogenerated"] is False
    assert datetime.fromisoformat(result["snapshots"][0]["mtime"])
    assert result["snapshots"][0]["file_count"] == 1
    assert result["snapshots"][0]["total_bytes"] == len("auto")

    all_result = s.list_snapshots(tmp_path, limit=20)
    assert [item["name"] for item in all_result["snapshots"]] == [auto.name, new.name, old.name]
    assert all_result["snapshots"][2]["file_count"] == 2

    host_result = _Host()._handle_list_snapshots({"projectPath": str(tmp_path), "limit": 1})
    assert host_result["count"] == 1 and host_result["total"] == 3


def test_list_snapshots_missing_or_empty_directory(tmp_path):
    missing = s.list_snapshots(tmp_path)
    assert missing["success"] is True
    assert missing["count"] == 0 and missing["total"] == 0
    assert missing["snapshots"] == []
    assert "No snapshots directory" in missing["note"]

    (tmp_path / "snapshots").mkdir()
    empty = s.list_snapshots(tmp_path)
    assert empty["success"] is True
    assert empty["count"] == 0 and empty["total"] == 0
    assert empty["snapshots"] == []

    invalid = _Host()._handle_list_snapshots({"projectPath": str(tmp_path), "limit": 0})
    assert invalid["success"] is False and "positive integer" in invalid["message"]


# ---------------------------------------------------------------------------
# Undo / restore
# ---------------------------------------------------------------------------


def test_undo_last_mutation_picks_newest_and_takes_pre_restore_snapshot(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "proj.kicad_pcb").write_text("current-board", encoding="utf-8")
    (project / "notes.txt").write_text("current-notes", encoding="utf-8")
    older = _snapshot(
        project,
        "proj_snapshot_older",
        {"proj.kicad_pcb": "older-board", "notes.txt": "older-notes"},
        mtime=1_700_000_000,
    )
    newest = _snapshot(
        project,
        "proj_snapshot_newest",
        {"proj.kicad_pcb": "restored-board", "notes.txt": "restored-notes"},
        mtime=1_700_000_100,
    )

    result = _Host()._handle_undo_last_mutation({"projectPath": str(project)})
    assert result["success"] is True
    assert result["snapshot_path"] == str(newest.resolve())
    assert result["snapshot_name"] == newest.name
    assert (project / "proj.kicad_pcb").read_text(encoding="utf-8") == "restored-board"
    assert (project / "notes.txt").read_text(encoding="utf-8") == "restored-notes"
    assert sorted(result["restored_files"]) == ["notes.txt", "proj.kicad_pcb"]

    pre = Path(result["pre_restore_snapshot"])
    assert pre.is_dir()
    assert pre.parent == (project / "snapshots").resolve()
    assert (pre / "proj.kicad_pcb").read_text(encoding="utf-8") == "current-board"
    assert not (pre / "snapshots").exists()
    # No recursive snapshot nesting: the older snapshot is untouched, only a
    # pre-restore directory was added alongside the existing snapshot dirs.
    assert older.is_dir()
    top_level = sorted(p.name for p in (project / "snapshots").iterdir() if p.is_dir())
    assert newest.name in top_level and pre.name in top_level
    assert not any(p.name.startswith("snapshots") for p in pre.iterdir())


def test_undo_last_mutation_explicit_path_and_no_pre_restore(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "a.txt").write_text("current", encoding="utf-8")
    chosen = _snapshot(project, "proj_snapshot_chosen", {"a.txt": "chosen"}, mtime=1_700_000_000)
    _snapshot(project, "proj_snapshot_newer", {"a.txt": "newer"}, mtime=1_700_000_500)
    before_snapshots = sorted(p.name for p in (project / "snapshots").iterdir())

    result = _Host()._handle_undo_last_mutation(
        {
            "projectPath": str(project),
            "snapshotPath": str(chosen),
            "preRestoreSnapshot": False,
        }
    )
    assert result["success"] is True
    assert result["snapshot_path"] == str(chosen.resolve())
    assert result["pre_restore_snapshot"] is None
    assert (project / "a.txt").read_text(encoding="utf-8") == "chosen"
    assert sorted(p.name for p in (project / "snapshots").iterdir()) == before_snapshots


def test_undo_last_mutation_error_cases(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    host = _Host()
    none = host._handle_undo_last_mutation({"projectPath": str(project)})
    assert none["success"] is False and "No snapshots found" in none["message"]

    missing_dir = host._handle_undo_last_mutation({"projectPath": str(project / "nope")})
    assert missing_dir["success"] is False and "not found" in missing_dir["message"]

    snapshot = _snapshot(project, "proj_snapshot_one", {"x.txt": "x"})
    (project / "snapshots").mkdir(exist_ok=True)
    for bad in (project, project / "snapshots", project / "missing-snapshot"):
        result = host._handle_undo_last_mutation(
            {"projectPath": str(project), "snapshotPath": str(bad)}
        )
        assert result["success"] is False, bad
    assert snapshot.is_dir()


def test_restore_skips_snapshot_directories_inside_a_snapshot(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    (project / "a.txt").write_text("current", encoding="utf-8")
    snap = _snapshot(
        project,
        "proj_snapshot_weird",
        {"a.txt": "old", "snapshots/nested/secret.txt": "should-not-copy"},
    )
    result = s.restore_snapshot_files(project, snap, pre_restore=False)
    assert result["success"] is True
    assert (project / "a.txt").read_text(encoding="utf-8") == "old"
    assert not (project / "snapshots" / "nested" / "secret.txt").exists()
    assert "snapshots/nested/secret.txt" not in result["restored_files"]


# ---------------------------------------------------------------------------
# Mutation classification / helpers
# ---------------------------------------------------------------------------


def test_is_mutating_command():
    assert s.is_mutating_command("move_component") is True
    assert s.is_mutating_command("add_schematic_wire") is True
    assert s.is_mutating_command("restore_snapshot") is True
    assert s.is_mutating_command("undo_last_mutation") is True
    assert s.is_mutating_command("get_board_info") is False
    assert s.is_mutating_command("list_snapshots") is False
    assert s.is_mutating_command("diff_snapshots") is False
    assert s.is_mutating_command("get_safety_policy") is False
    assert s.is_mutating_command("set_safety_policy") is False
    assert s.is_mutating_command("plan_panel") is False


def test_should_auto_snapshot_policy_and_env():
    defaults = {"autoSnapshot": False, "blockWritesWhileLocked": False}
    enabled = {"autoSnapshot": True, "blockWritesWhileLocked": False}
    assert s.should_auto_snapshot("move_component", defaults, None) is False
    assert s.should_auto_snapshot("move_component", enabled, None) is True
    assert s.should_auto_snapshot("move_component", defaults, "1") is True
    assert s.should_auto_snapshot("move_component", defaults, "0") is False
    assert s.should_auto_snapshot("get_board_info", enabled, "1") is False
    for excluded in (
        "restore_snapshot",
        "diff_snapshots",
        "snapshot_project",
        "list_snapshots",
        "undo_last_mutation",
        "get_safety_policy",
        "set_safety_policy",
        "get_session_controls",
    ):
        assert s.should_auto_snapshot(excluded, enabled, "1") is False, excluded
    assert s.should_auto_snapshot("add_layer", enabled, None, mutating_commands={"add_layer"})


def test_locked_refusal(tmp_path):
    policy_off = {"autoSnapshot": False, "blockWritesWhileLocked": False}
    policy_on = {"autoSnapshot": False, "blockWritesWhileLocked": True}
    (tmp_path / "proj.kicad_pro.lck").write_text("", encoding="utf-8")

    assert s.locked_refusal("move_component", tmp_path, policy_off) is None
    assert s.locked_refusal("get_board_info", tmp_path, policy_on) is None
    assert s.locked_refusal("move_component", None, policy_on) is None

    refusal = s.locked_refusal("move_component", tmp_path, policy_on)
    assert refusal["success"] is False
    assert refusal["message"].startswith("Refusing move_component: KiCad lock file(s) present")
    assert "proj.kicad_pro.lck" in refusal["message"]
    assert refusal["lock_files"] == [str(tmp_path / "proj.kicad_pro.lck")]

    other = tmp_path / "clean"
    other.mkdir()
    assert s.locked_refusal("move_component", other, policy_on) is None


# ---------------------------------------------------------------------------
# Session controls
# ---------------------------------------------------------------------------


def test_get_session_controls_env_and_project(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_OPERATING_MODE", raising=False)
    monkeypatch.delenv("KICAD_MCP_TOOLBOXES", raising=False)
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    monkeypatch.delenv("KICAD_MCP_DEV", raising=False)
    host = _Host()
    base = host._handle_get_session_controls({})
    assert base["success"] is True
    assert base["operating_mode"] == {"raw": None, "mode": "write", "unrecognised": None}
    assert base["toolboxes"] is None
    assert base["auto_snapshot"] == {"raw": None, "enabled": False}
    assert base["dev_mode_present"] is False
    assert base["project"] is None
    assert "TypeScript server layer" in base["coverage"]

    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "Read-Only")
    assert host._handle_get_session_controls({})["operating_mode"]["mode"] == "readonly"
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "experimental")
    assert host._handle_get_session_controls({})["operating_mode"] == {
        "raw": "experimental",
        "mode": "readonly",
        "unrecognised": "experimental",
    }
    monkeypatch.setenv("KICAD_MCP_OPERATING_MODE", "MANUFACTURING")
    monkeypatch.setenv("KICAD_MCP_TOOLBOXES", "core,schematic")
    monkeypatch.setenv("KICAD_MCP_AUTO_SNAPSHOT", "1")
    monkeypatch.setenv("KICAD_MCP_DEV", "")
    report = host._handle_get_session_controls({})
    assert report["operating_mode"]["mode"] == "manufacturing"
    assert report["toolboxes"] == "core,schematic"
    assert report["auto_snapshot"] == {"raw": "1", "enabled": True}
    assert report["dev_mode_present"] is True

    project = tmp_path / "proj"
    project.mkdir()
    _write_policy(project, autoSnapshot=True)
    (project / "proj.kicad_pro.lck").write_text("", encoding="utf-8")
    _snapshot(project, "proj_snapshot_auto_before_move_component_x", {"a": "1"}, mtime=1_700_000_200)
    _snapshot(project, "proj_snapshot_manual", {"b": "2"}, mtime=1_700_000_000)
    with_project = host._handle_get_session_controls({"projectPath": str(project)})
    info = with_project["project"]
    assert info["exists"] is True
    assert info["policy"] == {"autoSnapshot": True, "blockWritesWhileLocked": False}
    assert info["locked"] is True and len(info["lock_files"]) == 1
    assert info["snapshot_count"] == 2
    assert info["latest_snapshot"] == "proj_snapshot_auto_before_move_component_x"
    assert info["policy_auto_snapshot"] is True
    assert info["auto_snapshot_enabled"] is True
    assert info["auto_snapshot_source"] == "both"

    missing = host._handle_get_session_controls({"projectPath": str(project / "nope")})
    assert missing["project"]["exists"] is False


# ---------------------------------------------------------------------------
# handle_command enforcement (lightweight fake interface, no pcbnew)
# ---------------------------------------------------------------------------


class _FakeBoard:
    def __init__(self, path: Path):
        self.path = path

    def GetFileName(self) -> str:
        return str(self.path)


def _fake_iface(events, board: Path = None):
    iface = KiCADInterface.__new__(KiCADInterface)
    iface.use_ipc = False
    iface.ipc_board_api = None
    iface.session_backend = None
    iface.session_board_path = None
    iface.board = _FakeBoard(board) if board is not None else None
    iface._board_switch_note = None
    iface._last_auto_save_status = None
    iface._board_disk_signature = None
    iface._current_project_path = None
    iface._refuse_if_schematic_open = lambda command, params: None
    iface._live_board_access = lambda command, params: None
    iface._load_board_named_by_params = lambda command, params: None
    iface._result_backend_for_command = lambda command, result: "swig"
    iface._auto_save_board = lambda: {"saved": True}

    def handler(name):
        def run(params):
            events.append(("run", name))
            return {"success": True, "message": f"{name} done"}

        return run

    def snapshot(params):
        events.append(("snapshot", params.get("label"), params.get("projectPath")))
        return {"success": True, "snapshotPath": "fake"}

    iface._handle_snapshot_project = snapshot
    iface.command_routes = {
        "move_component": handler("move_component"),
        "get_board_info": handler("get_board_info"),
        "undo_last_mutation": handler("undo_last_mutation"),
        "snapshot_project": handler("snapshot_project"),
    }
    return iface


def test_handle_command_policy_auto_snapshot_before_mutation(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    project = tmp_path
    _write_policy(project, autoSnapshot=True)
    events = []
    iface = _fake_iface(events)
    result = iface.handle_command("move_component", {"projectPath": str(project)})
    assert result["success"] is True
    assert events[0] == ("snapshot", "auto_before_move_component", str(project))
    assert events[1] == ("run", "move_component")

    # Read-only command: no snapshot.
    events.clear()
    result = iface.handle_command("get_board_info", {"projectPath": str(project)})
    assert result["success"] is True
    assert events == [("run", "get_board_info")]

    # Undo/restore/snapshot commands are never auto-snapshotted.
    for command in ("undo_last_mutation", "snapshot_project"):
        events.clear()
        result = iface.handle_command(command, {"projectPath": str(project)})
        assert result["success"] is True
        assert events == [("run", command)], command


def test_handle_command_policy_uses_board_dir_when_params_absent(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    _write_policy(tmp_path, autoSnapshot=True)
    board = tmp_path / "proj.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    events = []
    iface = _fake_iface(events, board=board)
    result = iface.handle_command("move_component", {})
    assert result["success"] is True
    assert events[0] == ("snapshot", "auto_before_move_component", str(tmp_path))


def test_handle_command_env_auto_snapshot_without_policy(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_AUTO_SNAPSHOT", "1")
    events = []
    iface = _fake_iface(events)
    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events[0] == ("snapshot", "auto_before_move_component", str(tmp_path))


def test_handle_command_snapshot_failure_never_blocks(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    _write_policy(tmp_path, autoSnapshot=True)
    events = []
    iface = _fake_iface(events)
    iface._handle_snapshot_project = lambda params: {"success": False, "message": "disk full"}
    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events == [("run", "move_component")]

    events.clear()
    iface._handle_snapshot_project = lambda params: (_ for _ in ()).throw(RuntimeError("boom"))
    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events == [("run", "move_component")]


def test_handle_command_locked_refuses_before_running(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    _write_policy(tmp_path, blockWritesWhileLocked=True)
    lck = tmp_path / "proj.kicad_pro.lck"
    lck.write_text("", encoding="utf-8")
    events = []
    iface = _fake_iface(events)

    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is False
    assert result["message"].startswith(
        "Refusing move_component: KiCad lock file(s) present"
    )
    assert events == []

    # The lock does not block read-only commands.
    result = iface.handle_command("get_board_info", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events == [("run", "get_board_info")]

    # Removing the lock lets the mutation run.
    lck.unlink()
    events.clear()
    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events == [("run", "move_component")]


def test_handle_command_lock_guard_inactive_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("KICAD_MCP_AUTO_SNAPSHOT", raising=False)
    (tmp_path / "proj.kicad_pro.lck").write_text("", encoding="utf-8")
    events = []
    iface = _fake_iface(events)
    result = iface.handle_command("move_component", {"projectPath": str(tmp_path)})
    assert result["success"] is True
    assert events == [("run", "move_component")]


def test_parse_operating_mode_matches_typescript():
    assert s.parse_operating_mode(None)["mode"] == "write"
    assert s.parse_operating_mode("   ")["mode"] == "write"
    assert s.parse_operating_mode("ReadOnly")["mode"] == "readonly"
    assert s.parse_operating_mode("read-only")["mode"] == "readonly"
    assert s.parse_operating_mode("read_only")["mode"] == "readonly"
    assert s.parse_operating_mode("manufacturing")["mode"] == "manufacturing"
    bad = s.parse_operating_mode("experimental")
    assert bad["mode"] == "readonly" and bad["unrecognised"] == "experimental"
