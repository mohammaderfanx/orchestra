"""Manage the shared .agent/ directory (plan, task, report, history, state)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from .models import ArchitectResponse, State, utc_now

PLAN_TEMPLATE = """\
# Plan

## Goal
{goal}

## Milestones
- [ ] (The Architect breaks the goal into small, verifiable milestones on the first iteration)

## Progress log
_No iterations yet._
"""


def extract_title(markdown: str) -> str:
    for line in markdown.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:120]
    return "(untitled task)"


class StateManager:
    def __init__(self, root: Path, agent_dir: str = ".agent"):
        self.root = Path(root)
        self.dir = self.root / agent_dir
        self.plan_path = self.dir / "plan.md"
        self.task_path = self.dir / "task.md"
        self.report_path = self.dir / "report.md"
        self.notes_path = self.dir / "executor_notes.md"
        self.state_path = self.dir / "state.json"
        self.history_dir = self.dir / "history"
        self.archive_dir = self.dir / "archive"

    # ------------------------------------------------------------------ low-level
    @staticmethod
    def _atomic_write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp, path)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    @staticmethod
    def _read(path: Path) -> Optional[str]:
        return path.read_text(encoding="utf-8") if path.exists() else None

    # ------------------------------------------------------------------ lifecycle
    def exists(self) -> bool:
        return self.state_path.exists()

    def init_layout(self, goal: str = "", force: bool = False) -> State:
        """Create .agent/ with plan.md and state.json. Existing files are kept unless force."""
        self.dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(exist_ok=True)
        if force or not self.plan_path.exists():
            self.write_plan(
                PLAN_TEMPLATE.format(goal=goal or "(set with `orchestrator run --goal`)")
            )
        if force or not self.state_path.exists():
            state = State(goal=goal)
            self.save_state(state)
            return state
        return self.load_state()

    def archive_run(self) -> Optional[Path]:
        """Move current plan/task/report/history/state into .agent/archive/<timestamp>/."""
        if not self.exists():
            return None
        stamp = utc_now().replace(":", "").replace("-", "")
        target = self.archive_dir / stamp
        target.mkdir(parents=True, exist_ok=True)
        for p in (
            self.plan_path,
            self.task_path,
            self.report_path,
            self.notes_path,
            self.state_path,
        ):
            if p.exists():
                shutil.move(str(p), target / p.name)
        if self.history_dir.exists():
            shutil.move(str(self.history_dir), target / "history")
        return target

    def start_run(self, goal: str) -> State:
        """Fresh run: archive any previous run, write a new plan template and state."""
        self.archive_run()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.history_dir.mkdir(exist_ok=True)
        self.write_plan(PLAN_TEMPLATE.format(goal=goal))
        state = State(goal=goal)
        self.save_state(state)
        return state

    # ------------------------------------------------------------------ state.json
    def load_state(self) -> State:
        if not self.state_path.exists():
            raise FileNotFoundError(f"{self.state_path} not found. Run `orchestrator init` first.")
        return State.model_validate_json(self.state_path.read_text(encoding="utf-8"))

    def save_state(self, state: State) -> None:
        state.updated_at = utc_now()
        self._atomic_write(self.state_path, state.model_dump_json(indent=2) + "\n")

    # ------------------------------------------------------------------ markdown files
    def read_plan(self) -> str:
        return self._read(self.plan_path) or ""

    def write_plan(self, text: str) -> None:
        self._atomic_write(self.plan_path, text.rstrip() + "\n")

    def read_task(self) -> str:
        return self._read(self.task_path) or ""

    def write_task(self, text: str) -> None:
        self._atomic_write(self.task_path, text.rstrip() + "\n")

    def read_report(self) -> Optional[str]:
        return self._read(self.report_path)

    def write_report(self, text: str) -> None:
        self._atomic_write(self.report_path, text.rstrip() + "\n")

    def read_executor_notes(self) -> str:
        return self._read(self.notes_path) or ""

    def clear_executor_notes(self) -> None:
        if self.notes_path.exists():
            self.notes_path.unlink()

    # ------------------------------------------------------------------ history
    def _hist(self, iteration: int, suffix: str) -> Path:
        return self.history_dir / f"iter_{iteration:03d}_{suffix}"

    def archive_task(self, iteration: int) -> Path:
        dst = self._hist(iteration, "task.md")
        self._atomic_write(dst, self.read_task())
        return dst

    def archive_report(self, iteration: int) -> Path:
        dst = self._hist(iteration, "report.md")
        self._atomic_write(dst, self.read_report() or "")
        return dst

    def archive_decision(self, iteration: int, response: ArchitectResponse) -> Path:
        dst = self._hist(iteration, "decision.json")
        self._atomic_write(dst, response.model_dump_json(indent=2) + "\n")
        return dst

    def list_history(self) -> list[str]:
        if not self.history_dir.exists():
            return []
        return sorted(p.name for p in self.history_dir.iterdir() if p.is_file())

    @staticmethod
    def dump_json(data: object) -> str:
        return json.dumps(data, indent=2, ensure_ascii=False)
