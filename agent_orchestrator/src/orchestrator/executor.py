"""Run the Executor CLI and the verification commands, then assemble the report."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Optional

from .config import Config
from .git_tools import GitRepo
from .guardrails import compute_failure_signature, find_protected_paths
from .models import CommandResult, Report, State
from .state_manager import StateManager, extract_title


def tail_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"[... {len(text) - max_chars} chars omitted ...]\n{text[-max_chars:]}"


def render_command(template: str, task_file: str, iteration: int) -> str:
    return template.replace("{task_file}", task_file).replace("{iteration}", str(iteration))


def run_shell(
    command: str,
    cwd: Path,
    timeout: int,
    env: Optional[dict[str, str]] = None,
    max_chars: int = 6000,
) -> CommandResult:
    """Run a shell command, capturing combined stdout/stderr; kills the process group on timeout."""
    start = time.monotonic()
    posix = os.name == "posix"
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        errors="replace",
        start_new_session=posix,
    )
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=timeout)
        code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            if posix:
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        output, _ = proc.communicate()
        code = 124
    return CommandResult(
        command=command,
        exit_code=code,
        duration_seconds=time.monotonic() - start,
        timed_out=timed_out,
        output_tail=tail_text(output or "", max_chars),
    )


class Executor:
    """Executes .agent/task.md via the configured CLI and verifies the result."""

    def __init__(self, config: Config, root: Path, git: GitRepo, state_manager: StateManager):
        self.config = config
        self.root = Path(root)
        self.git = git
        self.sm = state_manager

    def run(self, iteration: int, state: State) -> Report:
        cfg = self.config
        task_md = self.sm.read_task()
        title = extract_title(task_md)
        base = self.git.head()
        self.sm.clear_executor_notes()

        task_rel = self.sm.task_path.relative_to(self.root).as_posix()
        env = {
            **os.environ,
            "AGENT_TASK_FILE": task_rel,
            "AGENT_ITERATION": str(iteration),
            "AGENT_ROOT": str(self.root),
        }
        command = render_command(cfg.executor.command_template, task_rel, iteration)
        exec_result = run_shell(
            command,
            self.root,
            cfg.executor.timeout_seconds,
            env=env,
            max_chars=cfg.executor.max_output_chars,
        )

        verifications = [
            run_shell(
                vc,
                self.root,
                cfg.executor.verify_timeout_seconds,
                env=env,
                max_chars=cfg.executor.max_output_chars,
            )
            for vc in cfg.executor.verify_commands
        ]

        changed = self.git.changed_files_since(base)
        protected = find_protected_paths(changed, cfg.guardrails.protected_paths)
        stat = self.git.diff_stat_since(base)
        signature = compute_failure_signature(exec_result, verifications)

        commit: Optional[str] = None
        if cfg.git.auto_commit:
            flag = "OK" if signature is None else "FAIL"
            commit = self.git.checkpoint(
                f"agent: iter {iteration} [{flag}] {title}", no_verify=cfg.git.commit_no_verify
            )

        return Report(
            iteration=iteration,
            task_title=title,
            base_commit=base,
            executor=exec_result,
            verifications=verifications,
            changed_files=changed,
            protected_hits=protected,
            diff_stat=stat,
            commit=commit,
            executor_notes=self.sm.read_executor_notes(),
            failure_signature=signature,
        )
