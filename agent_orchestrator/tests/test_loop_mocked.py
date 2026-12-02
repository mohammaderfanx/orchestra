"""End-to-end loop tests with a scripted Architect and a fake (or real shell) Executor."""

import subprocess

import pytest

from orchestrator.architect import (
    ArchitectContext,
    ArchitectResult,
    build_user_prompt,
    validate_response,
)
from orchestrator.config import Config, ExecutorConfig, GitConfig, GuardrailsConfig
from orchestrator.git_tools import GitRepo
from orchestrator.guardrails import compute_failure_signature, find_protected_paths
from orchestrator.loop import Orchestrator, OrchestratorError
from orchestrator.models import ArchitectResponse, CommandResult, Decision, Report, Status
from orchestrator.state_manager import StateManager, extract_title


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "README.md").write_text("hello\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def make_config(**guard) -> Config:
    return Config(
        executor=ExecutorConfig(command_template="true", verify_commands=[]),
        guardrails=GuardrailsConfig(**guard),
        git=GitConfig(),
    )


def resp(decision, task="", question=None, plan="# Plan\n- [ ] m1\n"):
    return ArchitectResponse(
        decision=decision,
        reasoning="because",
        updated_plan_markdown=plan,
        next_task_markdown=task,
        human_question=question,
    )


class ScriptedArchitect:
    def __init__(self, responses, tokens=(100, 50)):
        self.responses = list(responses)
        self.contexts: list[ArchitectContext] = []
        self.tokens = tokens

    def decide(self, ctx):
        self.contexts.append(ctx)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return ArchitectResult(r, *self.tokens)


class FakeExecutor:
    """Creates files, checkpoints via real git, and reports scripted verification results."""

    def __init__(self, root, git_repo, config, actions):
        self.root, self.git, self.config = root, git_repo, config
        self.actions = list(
            actions
        )  # each: dict(files={path: text}, exit=0, verify_exit=0, out="")
        self.calls = 0

    def run(self, iteration, state):
        action = self.actions[min(self.calls, len(self.actions) - 1)]
        self.calls += 1
        base = self.git.head()
        for rel, text in action.get("files", {}).items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        title = extract_title((self.root / ".agent" / "task.md").read_text())
        ex = CommandResult(command="fake-agent", exit_code=action.get("exit", 0))
        ver = CommandResult(
            command="pytest",
            exit_code=action.get("verify_exit", 0),
            output_tail=action.get("out", ""),
        )
        sig = compute_failure_signature(ex, [ver])
        changed = self.git.changed_files_since(base)
        commit = self.git.checkpoint(f"agent: iter {iteration} {title}")
        return Report(
            iteration=iteration,
            task_title=title,
            base_commit=base,
            executor=ex,
            verifications=[ver],
            changed_files=changed,
            protected_hits=find_protected_paths(changed, self.config.guardrails.protected_paths),
            commit=commit,
            failure_signature=sig,
        )


def build(repo, architect, actions, **guard):
    cfg = make_config(**guard)
    git_repo = GitRepo(repo)
    sm = StateManager(repo)
    sm.start_run("Build feature X")
    orch = Orchestrator(
        repo,
        cfg,
        architect,
        FakeExecutor(repo, git_repo, cfg, actions),
        git_repo,
        sm,
        log=lambda m: None,
    )
    return orch, sm, git_repo


def test_happy_path_two_tasks_then_done(repo):
    architect = ScriptedArchitect(
        [
            resp(Decision.NEXT_TASK, "# Add module\nDo it"),
            resp(Decision.NEXT_TASK, "# Add tests\nDo it"),
            resp(Decision.DONE),
        ]
    )
    actions = [{"files": {"src/mod.py": "x = 1\n"}}, {"files": {"tests/test_mod.py": "pass\n"}}]
    orch, sm, git_repo = build(repo, architect, actions)
    state = orch.run()

    assert state.status == Status.DONE
    assert state.iteration == 2
    assert state.branch == "agent/auto-dev" and git_repo.current_branch() == "agent/auto-dev"
    assert state.prompt_tokens == 300 and state.completion_tokens == 150
    assert state.estimated_cost_usd > 0
    assert {
        "iter_001_task.md",
        "iter_001_report.md",
        "iter_002_task.md",
        "iter_002_report.md",
    } <= set(sm.list_history())
    assert "SUCCESS" in sm.read_report()
    log = subprocess.run(
        ["git", "log", "--format=%s"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "agent: iter 1 [OK]" in log or "agent: iter 1 Add module" in log
    # Architect saw the report and diff of iteration 1 when planning iteration 2
    ctx2 = architect.contexts[1]
    assert ctx2.iteration == 2 and "Execution Report - Iteration 1" in ctx2.report
    assert "src/mod.py" in ctx2.git_diff
    assert architect.contexts[0].report is None


def test_needs_human_then_resume_passes_note(repo):
    architect = ScriptedArchitect(
        [
            resp(Decision.NEEDS_HUMAN, question="Which DB should I use?"),
            resp(Decision.DONE),
        ]
    )
    orch, sm, _ = build(repo, architect, [{}])
    state = orch.run()
    assert state.status == Status.PAUSED_FOR_HUMAN
    assert state.human_question == "Which DB should I use?"
    assert orch.step().status == Status.PAUSED_FOR_HUMAN  # step is a no-op while paused

    orch.resume(note="Use SQLite")
    state = orch.run()
    assert state.status == Status.DONE
    assert architect.contexts[-1].human_note == "Use SQLite"
    assert sm.load_state().human_note is None


def test_resume_rejects_running_state(repo):
    orch, _, _ = build(repo, ScriptedArchitect([resp(Decision.DONE)]), [{}])
    with pytest.raises(OrchestratorError):
        orch.resume()


def test_loop_detection_pauses_after_three_identical_failures(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# Fix it\nplease")])
    actions = [
        {
            "files": {"f.txt": str(i)},
            "verify_exit": 1,
            "out": "FAILED tests/test_a.py::test_x - assert False\n1 failed in 0.1s",
        }
        for i in range(10)
    ]
    orch, _, _ = build(repo, architect, actions, max_iterations=10, max_consecutive_failures=3)
    state = orch.run()
    assert state.status == Status.PAUSED_FOR_HUMAN
    assert state.iteration == 3
    assert "Loop detected" in state.stop_reason
    assert architect.contexts[-1].consecutive_failures == 2


def test_different_failures_do_not_trigger_loop_detection(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# t\nx")])
    actions = [
        {"files": {"a": "1"}, "verify_exit": 1, "out": "FAILED t.py::test_a"},
        {"files": {"a": "2"}, "verify_exit": 1, "out": "FAILED t.py::test_b"},
        {"files": {"a": "3"}, "verify_exit": 1, "out": "FAILED t.py::test_c"},
    ]
    orch, _, _ = build(repo, architect, actions, max_iterations=3)
    state = orch.run()
    assert state.status == Status.FAILED  # hit max_iterations, not loop detection
    assert "max_iterations" in state.stop_reason


def test_max_iterations_then_resume_grants_fresh_allowance(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# t\nx")])
    actions = [{"files": {f"f{i}.txt": "x"}} for i in range(10)]
    orch, _, _ = build(repo, architect, actions, max_iterations=2)
    state = orch.run()
    assert state.status == Status.FAILED and state.iteration == 2
    orch.resume()
    state = orch.run()
    assert state.status == Status.FAILED and state.iteration == 4


def test_architect_can_declare_done_after_last_allowed_iteration(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# t\nx"), resp(Decision.DONE)])
    orch, _, _ = build(repo, architect, [{"files": {"a": "1"}}], max_iterations=1)
    assert orch.run().status == Status.DONE


def test_protected_path_modification_pauses(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# CI\nx"), resp(Decision.DONE)])
    actions = [{"files": {".github/workflows/ci.yml": "on: push\n"}}]
    orch, _, _ = build(repo, architect, actions)
    state = orch.run()
    assert state.status == Status.PAUSED_FOR_HUMAN
    assert ".github/workflows/ci.yml" in state.stop_reason
    assert "Protected paths modified" in orch.sm.read_report()


def test_protected_path_only_warns_when_not_blocking(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# CI\nx"), resp(Decision.DONE)])
    actions = [{"files": {".env.local": "A=1\n"}}]
    orch, _, _ = build(repo, architect, actions, block_on_protected_paths=False)
    assert orch.run().status == Status.DONE
    assert "Protected paths modified" in orch.sm.read_report()


def test_token_budget_stops_run(repo):
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# t\nx")], tokens=(600, 600))
    actions = [{"files": {"f0.txt": "x"}}]
    orch, _, _ = build(repo, architect, actions, max_total_tokens=1000)
    state = orch.run()
    assert state.status == Status.FAILED and "Token budget" in state.stop_reason
    assert state.iteration == 1


def test_real_executor_runs_shell_and_verifies(repo):
    cfg = Config(
        executor=ExecutorConfig(
            command_template='bash -c "echo hello > out.txt; echo done > .agent/executor_notes.md"',
            verify_commands=["test -f out.txt", "false"],
        ),
        guardrails=GuardrailsConfig(max_consecutive_failures=2),
        git=GitConfig(),
    )
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# Make out.txt\nx")])
    sm = StateManager(repo)
    sm.start_run("goal")
    orch = Orchestrator(repo, cfg, architect, state_manager=sm, log=lambda m: None)
    state = orch.run()
    report = sm.read_report()
    assert (repo / "out.txt").read_text().strip() == "hello"
    assert "Verification `false`" in report and "FAIL" in report
    assert "out.txt" in report and "done" in report  # changed file + executor notes
    assert state.status == Status.PAUSED_FOR_HUMAN and "Loop detected" in state.stop_reason


def test_real_executor_timeout_is_reported(repo):
    cfg = Config(
        executor=ExecutorConfig(command_template="sleep 5", timeout_seconds=1),
        git=GitConfig(auto_commit=False),
    )
    sm = StateManager(repo)
    sm.start_run("goal")
    architect = ScriptedArchitect([resp(Decision.NEXT_TASK, "# t\nx")])
    orch = Orchestrator(repo, cfg, architect, state_manager=sm, log=lambda m: None)
    orch.prepare_git(sm.load_state())
    orch.step()
    assert "TIMEOUT" in sm.read_report()
    assert sm.load_state().failure_history == ["executor:timeout"]


def test_architect_response_validation_and_prompt():
    assert validate_response(resp(Decision.NEXT_TASK, "")) is not None
    assert validate_response(resp(Decision.DONE, "stray task")) is not None
    assert validate_response(resp(Decision.NEEDS_HUMAN)) is not None
    assert validate_response(resp(Decision.NEEDS_HUMAN, question="q")) is None
    assert validate_response(resp(Decision.NEXT_TASK, "# t")) is None
    ctx = ArchitectContext(
        goal="g",
        plan="# P",
        iteration=1,
        max_iterations=10,
        iterations_left=10,
        report=None,
        git_status="",
        git_diff="",
        file_listing=["a.py"],
    )
    prompt = build_user_prompt(ctx)
    assert "first iteration" in prompt and "<repo_files>" in prompt and "a.py" in prompt
