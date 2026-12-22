"""Handlers of the board tools that do a whole job or leave everything as it was."""

import logging
import os
import tempfile
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("kicad_interface")


def _restore_file(path: str, content: Optional[bytes]) -> None:
    """Put a file back to *content*; None means that it did not exist."""
    if content is None:
        if os.path.exists(path):
            os.remove(path)
        return
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        if os.path.exists(path):
            os.chmod(temp, os.stat(path).st_mode & 0o777)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.remove(temp)
        raise


class BoardLayoutHandlersMixin:
    """place_parts and setup_board for KiCADInterface."""

    def _board_job(
        self,
        params: Dict[str, Any],
        job: Callable[[], Dict[str, Any]],
        extra_files: Callable[[str], List[str]] = lambda path: [],
    ) -> Dict[str, Any]:
        """Run *job* on the loaded board and save; without success nothing has changed.

        A preview works on the same board in memory, so afterwards the board is loaded
        again from its file. That would drop edits that are only in memory: with such
        edits the job is refused.
        """
        path = self._current_board_path()  # type: ignore[attr-defined]
        if not path:
            text = "FAILED: no board is loaded. Give boardPath, the absolute .kicad_pcb path."
            return {"success": False, "message": text, "text": text}
        if self._memory_holds_unsaved_changes():  # type: ignore[attr-defined]
            text = (
                "FAILED, nothing changed: the open board has changes that are not in its file. "
                "Run save_project to keep them or reload_board to drop them, then call again."
            )
            return {"success": False, "message": text, "text": text}
        kept: Dict[str, Optional[bytes]] = {}
        for name in extra_files(path):
            kept[name] = None
            if os.path.exists(name):
                with open(name, "rb") as fh:
                    kept[name] = fh.read()
        try:
            result = job()
        except Exception as exc:  # noqa: BLE001 - reported, and everything is put back
            logger.error(f"board job failed: {exc}", exc_info=True)
            text = f"FAILED, nothing changed: {exc}"
            result = {"success": False, "message": str(exc), "text": text}
        if result.get("success") and not result.get("dryRun"):
            saved = self._auto_save_board()  # type: ignore[attr-defined]
            if saved.get("saved"):
                self._last_auto_save_status = saved
                return result
            why = saved.get("warning") or saved.get("error") or saved.get("skipped")
            text = f"FAILED, nothing changed: the board could not be saved: {why}"
            result = {"success": False, "message": text, "text": text}
        problems = []
        for name, content in kept.items():
            try:
                _restore_file(name, content)
            except OSError as exc:
                problems.append(f"{name} could not be put back: {exc}")
        if not self._reload_board_file():  # type: ignore[attr-defined]
            problems.append("the board could not be loaded again: call open_project")
        if problems:
            result.setdefault("warnings", []).extend(problems)
        return result

    def _handle_place_parts(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands.part_placement import place_parts

        return self._board_job(params, lambda: place_parts(self.board, params))  # type: ignore

    def _handle_setup_board(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from commands import board_setup as setup

        dry = bool(params.get("dryRun", False))

        def job() -> Dict[str, Any]:
            try:
                plan = setup.Plan(self.board, params)  # type: ignore[attr-defined]
            except setup.SetupError as exc:
                text = f"FAILED, nothing changed: {exc}"
                return {"success": False, "message": str(exc), "text": text}
            if dry:
                head = "Preview, nothing saved. setup_board would set:"
                text = "\n".join([head, *plan.lines()])
                return {"success": True, "dryRun": True, "message": head, "text": text}
            return {
                "success": True,
                "message": "Board set up and saved.",
                "warnings": setup.apply(plan, self),
            }

        result = self._board_job(params, job, setup.project_files)
        if result.get("success") and not dry:
            path = self._current_board_path()  # type: ignore[attr-defined]
            try:
                lines = setup.read_back(path)
            except Exception as exc:  # noqa: BLE001 - the work is saved, only unproven
                lines = [f"not verified: the saved files could not be read back: {exc}"]
            result["text"] = "\n".join(["Board set up and saved. Now in the files:", *lines])
        return result
