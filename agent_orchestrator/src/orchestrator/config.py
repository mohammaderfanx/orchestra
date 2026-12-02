"""Load and validate config.yaml (+ .env)."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class ConfigError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ArchitectConfig(_Strict):
    model: str = "gpt-4.1"
    api_key_env: str = "OPENAI_API_KEY"
    base_url: Optional[str] = None
    max_diff_chars: int = Field(12000, ge=500)
    max_diff_lines: int = Field(400, ge=10)
    max_report_chars: int = Field(8000, ge=500)
    max_file_listing: int = Field(300, ge=0)
    max_output_tokens: int = Field(8000, ge=500)
    temperature: Optional[float] = None
    validation_retries: int = Field(2, ge=0, le=5)
    input_cost_per_1m_usd: float = Field(2.0, ge=0)
    output_cost_per_1m_usd: float = Field(8.0, ge=0)


class ExecutorConfig(_Strict):
    command_template: str
    verify_commands: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(1800, ge=1)
    verify_timeout_seconds: int = Field(600, ge=1)
    max_output_chars: int = Field(6000, ge=200)

    @field_validator("command_template")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("executor.command_template must not be empty")
        return v


class GuardrailsConfig(_Strict):
    max_iterations: int = Field(10, ge=1)
    max_consecutive_failures: int = Field(3, ge=2)
    protected_paths: list[str] = Field(
        default_factory=lambda: [
            ".github/workflows/",
            ".env*",
            "**/migrations/",
            "*.pem",
            "*.key",
        ]
    )
    block_on_protected_paths: bool = True
    max_total_tokens: Optional[int] = Field(None, ge=1)
    max_cost_usd: Optional[float] = Field(None, gt=0)


class GitConfig(_Strict):
    auto_commit: bool = True
    use_branch: bool = True
    branch_prefix: str = "agent/"
    branch_name: str = "auto-dev"
    commit_no_verify: bool = True

    @property
    def full_branch(self) -> str:
        return f"{self.branch_prefix}{self.branch_name}"


class Config(_Strict):
    architect: ArchitectConfig = Field(default_factory=ArchitectConfig)
    executor: ExecutorConfig
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    git: GitConfig = Field(default_factory=GitConfig)


DEFAULT_CONFIG_YAML = """\
# Orchestrator configuration. Copy to config.yaml (`orchestrator init` does this for you).

architect:
  model: gpt-4.1               # any chat model that supports Structured Outputs (e.g. o3)
  api_key_env: OPENAI_API_KEY  # env var (or .env entry) holding the key
  base_url: null               # optional OpenAI-compatible endpoint
  max_diff_chars: 12000        # git diff sent to the Architect is truncated to this size ...
  max_diff_lines: 400          # ... and this many lines
  max_report_chars: 8000       # latest report is truncated to this size
  max_file_listing: 300        # max tracked file paths listed to the Architect
  max_output_tokens: 8000
  temperature: null            # leave null for reasoning models (o-series)
  validation_retries: 2        # re-ask if the structured answer is inconsistent
  input_cost_per_1m_usd: 2.0   # used only for the cost estimate; keep in sync with pricing
  output_cost_per_1m_usd: 8.0

executor:
  # Executed through the shell from the repo root. {task_file} is replaced with
  # ".agent/task.md". The task is also available as $AGENT_TASK_FILE.
  command_template: 'copilot -p "$(cat {task_file})" --allow-all-tools'
  verify_commands:
    - "pytest -q"
    - "ruff check ."
  timeout_seconds: 1800
  verify_timeout_seconds: 600
  max_output_chars: 6000       # output tail kept per command in the report

guardrails:
  max_iterations: 10
  max_consecutive_failures: 3  # identical failure N times in a row -> PAUSED_FOR_HUMAN
  protected_paths:             # glob patterns; trailing "/" = whole directory
    - ".github/workflows/"
    - ".env*"
    - "**/migrations/"
    - "*.pem"
    - "*.key"
  block_on_protected_paths: true   # false = only warn in the report
  max_total_tokens: null       # Architect token budget (null = unlimited)
  max_cost_usd: null           # estimated cost budget (null = unlimited)

git:
  auto_commit: true            # checkpoint commit after every iteration
  use_branch: true             # work on a dedicated branch
  branch_prefix: "agent/"
  branch_name: "auto-dev"      # -> agent/auto-dev
  commit_no_verify: true       # skip pre-commit hooks for checkpoint commits
"""


def load_config(path: Path, env_file: Optional[Path] = None) -> Config:
    """Load .env (if present) and validate the YAML config."""
    if env_file is None:
        env_file = path.parent / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=False)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}. Run `orchestrator init` first.")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at the top level.")
    try:
        return Config.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration in {path}:\n{exc}") from exc


def estimate_cost(cfg: ArchitectConfig, prompt_tokens: int, completion_tokens: int) -> float:
    return (
        prompt_tokens * cfg.input_cost_per_1m_usd + completion_tokens * cfg.output_cost_per_1m_usd
    ) / 1_000_000
