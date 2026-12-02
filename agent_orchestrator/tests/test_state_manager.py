import pytest

from orchestrator.config import DEFAULT_CONFIG_YAML, ConfigError, load_config
from orchestrator.git_tools import truncate_text
from orchestrator.models import ArchitectResponse, Decision, Status
from orchestrator.state_manager import StateManager, extract_title


def test_init_layout_creates_files(tmp_path):
    sm = StateManager(tmp_path)
    state = sm.init_layout(goal="Build X")
    assert sm.plan_path.exists() and sm.state_path.exists() and sm.history_dir.is_dir()
    assert "Build X" in sm.read_plan()
    assert state.status == Status.RUNNING


def test_init_does_not_overwrite_without_force(tmp_path):
    sm = StateManager(tmp_path)
    sm.init_layout(goal="A")
    sm.write_plan("custom plan")
    sm.init_layout(goal="B")
    assert sm.read_plan().strip() == "custom plan"
    sm.init_layout(goal="B", force=True)
    assert "B" in sm.read_plan()


def test_state_roundtrip(tmp_path):
    sm = StateManager(tmp_path)
    state = sm.init_layout(goal="G")
    state.iteration = 4
    state.status = Status.PAUSED_FOR_HUMAN
    state.failure_history = ["a", ""]
    sm.save_state(state)
    loaded = sm.load_state()
    assert loaded.iteration == 4
    assert loaded.status == Status.PAUSED_FOR_HUMAN
    assert loaded.failure_history == ["a", ""]
    assert not list(sm.dir.glob("*.tmp")) and not list(sm.dir.glob(".*.tmp"))


def test_load_state_missing_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        StateManager(tmp_path).load_state()


def test_history_archiving(tmp_path):
    sm = StateManager(tmp_path)
    sm.init_layout(goal="G")
    sm.write_task("# Task one\nbody")
    sm.write_report("# report one")
    sm.archive_task(1)
    sm.archive_report(1)
    sm.archive_decision(
        1,
        ArchitectResponse(
            decision=Decision.NEXT_TASK,
            reasoning="r",
            updated_plan_markdown="p",
            next_task_markdown="t",
        ),
    )
    assert sm.list_history() == ["iter_001_decision.json", "iter_001_report.md", "iter_001_task.md"]
    assert (sm.history_dir / "iter_001_task.md").read_text().startswith("# Task one")


def test_start_run_archives_previous_run(tmp_path):
    sm = StateManager(tmp_path)
    sm.init_layout(goal="old")
    sm.write_task("t")
    sm.archive_task(1)
    state = sm.start_run("new goal")
    assert state.goal == "new goal" and state.iteration == 0
    assert sm.list_history() == []
    archived = list(sm.archive_dir.iterdir())
    assert len(archived) == 1 and (archived[0] / "history" / "iter_001_task.md").exists()


def test_extract_title():
    assert extract_title("\n\n# Add parser  \nbody") == "Add parser"
    assert extract_title("") == "(untitled task)"


def test_truncate_text_char_and_line_budget():
    text = "\n".join(f"line {i}" for i in range(1000))
    out = truncate_text(text, max_chars=100000, max_lines=50)
    assert "lines truncated" in out and len(out.splitlines()) <= 52
    out = truncate_text("x" * 5000, max_chars=500)
    assert "chars truncated" in out and len(out) < 650
    assert truncate_text("short", 500, 10) == "short"


def test_config_example_matches_default_and_validates(tmp_path):
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    assert example.read_text() == DEFAULT_CONFIG_YAML
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(DEFAULT_CONFIG_YAML)
    cfg = load_config(cfg_file)
    assert cfg.guardrails.max_iterations == 10
    assert cfg.git.full_branch == "agent/auto-dev"


def test_config_rejects_unknown_keys_and_missing_file(tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("executor:\n  command_template: x\n  typo_key: 1\n")
    with pytest.raises(ConfigError):
        load_config(bad)
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")
