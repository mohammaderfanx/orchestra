"""Pydantic schemas shared across the orchestrator."""

import datetime as _dt
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Status(str, Enum):
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    PAUSED_FOR_HUMAN = "PAUSED_FOR_HUMAN"


class Decision(str, Enum):
    NEXT_TASK = "NEXT_TASK"
    DONE = "DONE"
    NEEDS_HUMAN = "NEEDS_HUMAN"


class ArchitectResponse(BaseModel):
    """Structured output the Architect must return (OpenAI Structured Outputs)."""

    decision: Decision = Field(
        description="NEXT_TASK to continue, DONE if every plan goal is verified, "
        "NEEDS_HUMAN for blockers, ambiguity or high-risk changes."
    )
    reasoning: str = Field(
        description="Concise rationale grounded in the latest report and git diff."
    )
    updated_plan_markdown: str = Field(
        description="Full updated content for .agent/plan.md (goal, milestones with "
        "checkboxes, progress log). Always provide the complete file."
    )
    next_task_markdown: str = Field(
        description="Complete task prompt for the Executor (scope, target files, acceptance "
        "criteria). Must be an empty string unless decision is NEXT_TASK."
    )
    human_question: Optional[str] = Field(
        default=None,
        description="Explanation and concrete question for the human. Only when decision is "
        "NEEDS_HUMAN, otherwise null.",
    )


class CommandResult(BaseModel):
    command: str
    exit_code: int
    duration_seconds: float = 0.0
    timed_out: bool = False
    output_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class Report(BaseModel):
    """Structured execution report written by the Executor runner."""

    iteration: int
    started_at: str = Field(default_factory=utc_now)
    task_title: str = ""
    base_commit: Optional[str] = None
    executor: CommandResult
    verifications: list[CommandResult] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    protected_hits: list[str] = Field(default_factory=list)
    diff_stat: str = ""
    commit: Optional[str] = None
    executor_notes: str = ""
    failure_signature: Optional[str] = None

    @property
    def success(self) -> bool:
        return self.executor.ok and all(v.ok for v in self.verifications)

    def blockers(self) -> list[str]:
        items: list[str] = []
        if self.executor.timed_out:
            items.append(f"Executor command timed out after {self.executor.duration_seconds:.0f}s.")
        elif not self.executor.ok:
            items.append(f"Executor command exited with code {self.executor.exit_code}.")
        for v in self.verifications:
            if not v.ok:
                kind = "timed out" if v.timed_out else f"exited with code {v.exit_code}"
                items.append(f"Verification `{v.command}` {kind}.")
        if self.protected_hits:
            items.append("Protected paths modified: " + ", ".join(self.protected_hits))
        if self.executor.ok and not self.changed_files:
            items.append("Executor finished without changing any files.")
        return items

    def to_markdown(self) -> str:
        lines = [
            f"# Execution Report - Iteration {self.iteration}",
            "",
            f"- **Result:** {'SUCCESS' if self.success else 'FAILURE'}",
            f"- **Task:** {self.task_title}",
            f"- **Started:** {self.started_at}",
            f"- **Checkpoint commit:** {self.commit or 'none'}",
            f"- **Failure signature:** {self.failure_signature or 'none'}",
            "",
            "## Executor command",
            f"- Command: `{self.executor.command}`",
            f"- Exit code: {self.executor.exit_code}"
            + (" (TIMEOUT)" if self.executor.timed_out else ""),
            f"- Duration: {self.executor.duration_seconds:.1f}s",
            "",
            "Output (tail):",
            "```text",
            self.executor.output_tail.strip() or "(no output)",
            "```",
            "",
            "## Verification",
        ]
        if not self.verifications:
            lines.append("No verification commands configured.")
        for v in self.verifications:
            lines += [
                "",
                f"### `{v.command}` - {'PASS' if v.ok else 'FAIL'} (exit {v.exit_code}, "
                f"{v.duration_seconds:.1f}s)",
                "```text",
                v.output_tail.strip() or "(no output)",
                "```",
            ]
        lines += ["", "## Changed files"]
        lines += [f"- {p}" for p in self.changed_files] or ["- (none)"]
        if self.diff_stat.strip():
            lines += ["", "```text", self.diff_stat.strip(), "```"]
        lines += ["", "## Open blockers / warnings"]
        lines += [f"- {b}" for b in self.blockers()] or ["- none"]
        if self.executor_notes.strip():
            lines += ["", "## Executor notes", self.executor_notes.strip()]
        return "\n".join(lines) + "\n"


class State(BaseModel):
    """Machine state persisted in .agent/state.json."""

    goal: str = ""
    iteration: int = 0
    run_start_iteration: int = 0
    status: Status = Status.RUNNING
    stop_reason: Optional[str] = None
    human_question: Optional[str] = None
    human_note: Optional[str] = None
    active_task_title: Optional[str] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: float = 0.0
    branch: Optional[str] = None
    base_commit: Optional[str] = None
    last_commit: Optional[str] = None
    last_iteration_base: Optional[str] = None
    failure_history: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def iterations_this_run(self) -> int:
        return self.iteration - self.run_start_iteration
