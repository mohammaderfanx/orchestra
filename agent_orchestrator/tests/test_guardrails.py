from orchestrator.config import GuardrailsConfig
from orchestrator.guardrails import (
    check_budget,
    check_iteration_limit,
    compute_failure_signature,
    detect_repeated_failure,
    find_protected_paths,
)
from orchestrator.models import CommandResult, State

PATTERNS = GuardrailsConfig().protected_paths


def cr(cmd="pytest", code=0, out="", timed_out=False):
    return CommandResult(command=cmd, exit_code=code, output_tail=out, timed_out=timed_out)


def test_protected_paths_default_patterns():
    paths = [
        ".github/workflows/ci.yml",
        ".env",
        ".env.local",
        "app/migrations/0001_init.py",
        "migrations/001.sql",
        "src/app.py",
        "deploy/server.pem",
        "docs/environment.md",
    ]
    hits = find_protected_paths(paths, PATTERNS)
    assert hits == sorted(
        [
            ".github/workflows/ci.yml",
            ".env",
            ".env.local",
            "app/migrations/0001_init.py",
            "migrations/001.sql",
            "deploy/server.pem",
        ]
    )


def test_protected_paths_no_false_positive_on_similar_names():
    assert find_protected_paths(["src/migrations_helper.py", "my.github/x"], PATTERNS) == []


def test_failure_signature_success_is_none():
    assert compute_failure_signature(cr("agent"), [cr(), cr("ruff")]) is None


def test_failure_signature_executor_exit_code_only():
    a = compute_failure_signature(cr("agent", 2, "boom 1"), [])
    b = compute_failure_signature(cr("agent", 2, "different output"), [])
    assert a == b == "executor:exit=2"
    assert compute_failure_signature(cr("agent", 124, timed_out=True), []) == "executor:timeout"


def test_failure_signature_uses_failed_test_ids_and_ignores_timing():
    out1 = "FAILED tests/test_a.py::test_x - assert 1 == 2\n== 1 failed in 0.12s =="
    out2 = "FAILED tests/test_a.py::test_x - assert 3 == 4\n== 1 failed in 9.80s =="
    s1 = compute_failure_signature(cr(), [cr("pytest", 1, out1)])
    s2 = compute_failure_signature(cr(), [cr("pytest", 1, out2)])
    s3 = compute_failure_signature(cr(), [cr("pytest", 1, "FAILED tests/test_b.py::test_y")])
    assert s1 == s2
    assert s1 != s3


def test_detect_repeated_failure():
    assert detect_repeated_failure(["a", "a"], 3) is None
    assert detect_repeated_failure(["a", "a", "a"], 3) == "a"
    assert detect_repeated_failure(["x", "a", "a", "a"], 3) == "a"
    assert detect_repeated_failure(["a", "a", "b"], 3) is None
    assert detect_repeated_failure(["", "", ""], 3) is None  # successes are not failures


def test_budget_and_iteration_limits():
    cfg = GuardrailsConfig(max_iterations=3, max_total_tokens=100, max_cost_usd=1.0)
    state = State(iteration=2)
    assert check_iteration_limit(state, cfg) is None
    state.iteration = 3
    assert "max_iterations" in check_iteration_limit(state, cfg)
    state.run_start_iteration = 3  # resume grants a fresh allowance
    assert check_iteration_limit(state, cfg) is None

    assert check_budget(state, cfg) is None
    state.prompt_tokens, state.completion_tokens = 60, 40
    assert "Token budget" in check_budget(state, cfg)
    state.prompt_tokens = state.completion_tokens = 0
    state.estimated_cost_usd = 1.5
    assert "Cost budget" in check_budget(state, cfg)
