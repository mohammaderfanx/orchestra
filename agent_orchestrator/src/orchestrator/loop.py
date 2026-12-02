"""The Architect -> Executor -> Verify loop."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional, Protocol

from .architect import ArchitectContext, ArchitectResult
from .config import Config, estimate_cost
from .executor import Executor
from .git_tools import GitRepo
from .guardrails import (
    check_budget,
    check_iteration_limit,
    detect_repeated_failure,
)
from .models import Decision, Report, State, Status
from .state_manager import StateManager, extract_title


class OrchestratorError(RuntimeError):
    pass


class ArchitectLike(Protocol):
    def decide(self, ctx: ArchitectContext) -> ArchitectResult: ...


class ExecutorLike(Protocol):
    def run(self, iteration: int, state: State) -> Report: ...


class Orchestrator:
    def __init__(
        self,
        root: Path,
        config: Config,
        architect: ArchitectLike,
        executor: Optional[ExecutorLike] = None,
        git: Optional[GitRepo] = None,
        state_manager: Optional[StateManager] = None,
        log: Callable[[str], None] = print,
    ):
        self.root = Path(root)
        self.config = config
        self.architect = architect
        self.git = git or GitRepo(self.root)
        self.sm = state_manager or StateManager(self.root)
        self.executor: ExecutorLike = executor or Executor(config, self.root, self.git, self.sm)
        self.log = log

    # ------------------------------------------------------------------ helpers
    def _stop(
        self, state: State, status: Status, reason: str, question: Optional[str] = None
    ) -> State:
        state.status = status
        state.stop_reason = reason
        state.human_question = question
        self.sm.save_state(state)
        self.log(f"[{status.value}] {reason}")
        return state

    def _consecutive_failures(self, state: State) -> int:
        count = 0
        for sig in reversed(state.failure_history):
            if not sig:
                break
            count += 1
        return count

    def _build_context(self, state: State) -> ArchitectContext:
        a = self.config.architect
        report = self.sm.read_report() if state.iteration > 0 else None
        if report and len(report) > a.max_report_chars:
            report = report[: a.max_report_chars] + "\n[... report truncated ...]"
        diff = ""
        if state.iteration > 0:
            diff = self.git.diff_since(
                state.last_iteration_base, a.max_diff_chars, a.max_diff_lines
            )
        sig = next((s for s in reversed(state.failure_history) if s), None)
        return ArchitectContext(
            goal=state.goal,
            plan=self.sm.read_plan(),
            iteration=state.iteration + 1,
            max_iterations=self.config.guardrails.max_iterations,
            iterations_left=self.config.guardrails.max_iterations - state.iterations_this_run,
            report=report,
            git_status=self.git.status_short(),
            git_diff=diff,
            file_listing=self.git.tracked_files(a.max_file_listing),
            human_note=state.human_note,
            consecutive_failures=self._consecutive_failures(state),
            recent_failure_signature=sig,
        )

    def prepare_git(self, state: State) -> None:
        """Make sure we are in a git repo and on the dedicated branch (once per run)."""
        if not self.git.is_repo():
            raise OrchestratorError(f"{self.root} is not inside a git repository.")
        if self.config.git.use_branch and self.config.git.auto_commit:
            state.branch = self.git.ensure_branch(self.config.git.full_branch)
            self.log(f"Working on branch {state.branch}")
        else:
            state.branch = self.git.current_branch()
        if state.base_commit is None:
            state.base_commit = self.git.head()
        if state.last_commit is None:
            state.last_commit = self.git.head()
        self.sm.save_state(state)

    # ------------------------------------------------------------------ one iteration
    def step(self) -> State:
        state = self.sm.load_state()
        if state.status != Status.RUNNING:
            self.log(f"Run is {state.status.value}; nothing to do.")
            return state
        if not state.goal.strip() and not self.sm.read_plan().strip():
            raise OrchestratorError("No goal. Use `orchestrator run --goal ...`.")

        reason = check_budget(state, self.config.guardrails)
        if reason:
            return self._stop(state, Status.FAILED, reason)

        n = state.iteration + 1
        self.log(f"--- Iteration {n}: Architect reviewing ---")
        result = self.architect.decide(self._build_context(state))
        resp = result.response
        state.prompt_tokens += result.prompt_tokens
        state.completion_tokens += result.completion_tokens
        state.estimated_cost_usd = estimate_cost(
            self.config.architect, state.prompt_tokens, state.completion_tokens
        )
        state.human_note = None
        self.sm.archive_decision(n, resp)
        if resp.updated_plan_markdown.strip():
            self.sm.write_plan(resp.updated_plan_markdown)
        self.log(f"Architect decision: {resp.decision.value} - {resp.reasoning}")

        if resp.decision == Decision.DONE:
            return self._stop(state, Status.DONE, f"Architect declared DONE: {resp.reasoning}")

        if resp.decision == Decision.NEEDS_HUMAN:
            question = resp.human_question or resp.reasoning
            return self._stop(
                state, Status.PAUSED_FOR_HUMAN, "Architect requested human input.", question
            )

        limit = check_iteration_limit(state, self.config.guardrails)
        if limit:
            return self._stop(state, Status.FAILED, limit)

        # NEXT_TASK: persist the task before executing so a crash leaves a consistent trail.
        self.sm.write_task(resp.next_task_markdown)
        state.iteration = n
        state.active_task_title = extract_title(resp.next_task_markdown)
        self.sm.archive_task(n)
        self.sm.save_state(state)
        self.log(f"Executor running task: {state.active_task_title}")

        try:
            report = self.executor.run(n, state)
        except Exception as exc:  # noqa: BLE001 - surface any runner crash as FAILED state
            self._stop(state, Status.FAILED, f"Executor runner crashed: {exc!r}")
            raise

        self.sm.write_report(report.to_markdown())
        self.sm.archive_report(n)
        state.last_iteration_base = report.base_commit
        state.last_commit = report.commit or self.git.head()
        state.failure_history = (state.failure_history + [report.failure_signature or ""])[-50:]
        self.sm.save_state(state)
        verdict = "SUCCESS" if report.success else f"FAILURE ({report.failure_signature})"
        self.log(f"Iteration {n} result: {verdict}; changed files: {len(report.changed_files)}")

        if report.protected_hits and self.config.guardrails.block_on_protected_paths:
            files = ", ".join(report.protected_hits)
            return self._stop(
                state,
                Status.PAUSED_FOR_HUMAN,
                f"Protected paths modified: {files}",
                f"Iteration {n} modified protected paths ({files}). Review the changes "
                "(`git diff`), roll back if unwanted, then resume.",
            )

        repeated = detect_repeated_failure(
            state.failure_history, self.config.guardrails.max_consecutive_failures
        )
        if repeated:
            n_fail = self.config.guardrails.max_consecutive_failures
            return self._stop(
                state,
                Status.PAUSED_FOR_HUMAN,
                f"Loop detected: same failure {n_fail} times in a row ({repeated}).",
                f"The same failure `{repeated}` repeated {n_fail} times. Please inspect "
                ".agent/report.md, fix or clarify, then resume.",
            )
        return state

    # ------------------------------------------------------------------ whole run
    def run(self) -> State:
        state = self.sm.load_state()
        if state.status == Status.RUNNING:
            self.prepare_git(state)
        while state.status == Status.RUNNING:
            state = self.step()
        return state

    def resume(self, note: Optional[str] = None) -> State:
        state = self.sm.load_state()
        if state.status not in (Status.PAUSED_FOR_HUMAN, Status.FAILED):
            raise OrchestratorError(
                f"Nothing to resume: status is {state.status.value} "
                "(resume works from PAUSED_FOR_HUMAN or FAILED)."
            )
        state.status = Status.RUNNING
        state.stop_reason = None
        state.human_question = None
        state.human_note = note
        state.failure_history = []
        state.run_start_iteration = state.iteration  # fresh iteration allowance
        self.sm.save_state(state)
        self.log("Resumed.")
        return state
