"""CLI entrypoint: init, run, step, status, resume, rollback."""

from __future__ import annotations

import argparse
import sys
from itertools import takewhile
from pathlib import Path
from typing import Optional, Sequence

from .architect import Architect, ArchitectError
from .config import DEFAULT_CONFIG_YAML, ConfigError, load_config
from .git_tools import GitError, GitRepo
from .loop import Orchestrator, OrchestratorError
from .models import Status
from .state_manager import StateManager

EXIT_BY_STATUS = {
    Status.RUNNING: 0,
    Status.DONE: 0,
    Status.PAUSED_FOR_HUMAN: 2,
    Status.FAILED: 1,
}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orchestrator", description=__doc__)
    p.add_argument("--root", default=".", help="repository root (default: cwd)")
    p.add_argument("--config", default="config.yaml", help="config file relative to --root")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="create .agent/ and config.yaml")
    sp.add_argument("--goal", default="")
    sp.add_argument("--force", action="store_true", help="overwrite existing .agent files/config")

    sp = sub.add_parser("run", help="run the autonomous loop")
    sp.add_argument("--goal", help="start a new run with this goal")
    sp.add_argument("--max-iterations", type=int, help="override guardrails.max_iterations")

    sub.add_parser("step", help="run exactly one iteration")

    sp = sub.add_parser("status", help="show run status")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("resume", help="resume a paused/failed run and continue")
    sp.add_argument("--note", help="guidance for the Architect (answer to its question)")
    sp.add_argument("--no-run", action="store_true", help="only flip state to RUNNING")

    sp = sub.add_parser("rollback", help="hard-reset the working tree to a commit (destructive)")
    sp.add_argument("--to", help="commit-ish (default: commit at start of the last iteration)")
    sp.add_argument("--yes", action="store_true", help="confirm the destructive reset")
    return p


def _log(msg: str) -> None:
    print(msg, flush=True)


def _ensure_gitignore(root: Path) -> None:
    path = root / ".gitignore"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if ".env" not in existing.splitlines():
        sep = "" if existing.endswith("\n") or not existing else "\n"
        path.write_text(existing + sep + ".env\n", encoding="utf-8")


def cmd_init(root: Path, args: argparse.Namespace) -> int:
    cfg_path = root / args.config
    sm = StateManager(root)
    sm.init_layout(goal=args.goal, force=args.force)
    if args.force or not cfg_path.exists():
        cfg_path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
        _log(f"Wrote {cfg_path}")
    else:
        _log(f"Kept existing {cfg_path}")
    _ensure_gitignore(root)
    _log(f"Initialised {sm.dir}")
    _log(
        "Next: set OPENAI_API_KEY (.env), edit executor.command_template, then `orchestrator run`."
    )
    return 0


def _make_orchestrator(root: Path, args: argparse.Namespace) -> Orchestrator:
    config = load_config(root / args.config)
    if getattr(args, "max_iterations", None):
        config.guardrails.max_iterations = args.max_iterations
    return Orchestrator(root, config, Architect(config.architect), log=_log)


def cmd_run(root: Path, args: argparse.Namespace) -> int:
    orch = _make_orchestrator(root, args)
    sm = orch.sm
    if args.goal:
        state = sm.load_state() if sm.exists() else None
        if state and state.status == Status.PAUSED_FOR_HUMAN:
            raise OrchestratorError("Run is paused; use `orchestrator resume` (or init --force).")
        if state and state.status == Status.RUNNING and state.iteration > 0:
            raise OrchestratorError(
                "A run is in progress. Run without --goal to continue, or `init --force` to reset."
            )
        sm.start_run(args.goal)
    elif not sm.exists():
        raise OrchestratorError('No run state. Use `orchestrator run --goal "..."`.')
    state = orch.run()
    return EXIT_BY_STATUS[state.status]


def cmd_step(root: Path, args: argparse.Namespace) -> int:
    orch = _make_orchestrator(root, args)
    if not orch.sm.exists():
        raise OrchestratorError("No run state. Use `orchestrator run --goal` or `init --goal`.")
    state = orch.sm.load_state()
    if state.status == Status.RUNNING and state.branch is None:
        orch.prepare_git(state)
    state = orch.step()
    return EXIT_BY_STATUS[state.status]


def cmd_status(root: Path, args: argparse.Namespace) -> int:
    sm = StateManager(root)
    if not sm.exists():
        print("No run state found. Run `orchestrator init`.")
        return 1
    state = sm.load_state()
    if args.json:
        print(state.model_dump_json(indent=2))
        return 0
    cap = ""
    try:
        cap = f" / {load_config(root / args.config).guardrails.max_iterations}"
    except ConfigError:
        pass
    print(f"Status:       {state.status.value}")
    print(f"Goal:         {state.goal or '(none)'}")
    print(f"Iteration:    {state.iteration}{cap} (this run: {state.iterations_this_run})")
    print(f"Active task:  {state.active_task_title or '(none)'}")
    print(f"Branch:       {state.branch or '(n/a)'}  last commit: {state.last_commit or '(none)'}")
    print(
        f"Tokens:       {state.prompt_tokens} prompt + {state.completion_tokens} completion "
        f"(~${state.estimated_cost_usd:.4f})"
    )
    fails = sum(1 for _ in takewhile(bool, reversed(state.failure_history)))
    print(f"Failure streak: {fails}")
    if state.stop_reason:
        print(f"Stop reason:  {state.stop_reason}")
    if state.human_question:
        print(f"Question:     {state.human_question}")
    return 0


def cmd_resume(root: Path, args: argparse.Namespace) -> int:
    orch = _make_orchestrator(root, args)
    orch.resume(note=args.note)
    if args.no_run:
        return 0
    state = orch.run()
    return EXIT_BY_STATUS[state.status]


def cmd_rollback(root: Path, args: argparse.Namespace) -> int:
    sm = StateManager(root)
    git = GitRepo(root)
    state = sm.load_state()
    target = args.to or state.last_iteration_base or state.base_commit
    if not target:
        raise OrchestratorError("No commit to roll back to; pass --to <commit>.")
    if not args.yes:
        print(f"Would run `git reset --hard {target}` (discarding later work). Re-run with --yes.")
        return 1
    git.rollback_to(target)
    state = sm.load_state() if sm.exists() else state  # .agent may have been reverted too
    state.status = Status.PAUSED_FOR_HUMAN
    state.stop_reason = f"Rolled back to {target}"
    state.last_commit = target
    state.last_iteration_base = None
    state.failure_history = []
    sm.save_state(state)
    print(f"Rolled back to {target}. Run paused; use `orchestrator resume` to continue.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root).resolve()
    handlers = {
        "init": cmd_init,
        "run": cmd_run,
        "step": cmd_step,
        "status": cmd_status,
        "resume": cmd_resume,
        "rollback": cmd_rollback,
    }
    try:
        return handlers[args.command](root, args)
    except (ConfigError, OrchestratorError, GitError, ArchitectError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted. State is saved; `orchestrator status` / `resume` to continue.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
