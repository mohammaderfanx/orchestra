# orchestra

Automates the manual *"generate prompt → run in Codespace → paste report back"* loop between two agents:

- **Architect** – plans and reviews through the OpenAI API (Structured Outputs, so the answer is always valid JSON).
- **Executor** – any coding CLI (GitHub Copilot CLI, a wrapper script, another agent) running inside the repo.

All communication happens through files and git in `.agent/`, so every step is inspectable, resumable and revertible.

```
        ┌──────────────── .agent/plan.md ◄───────────────┐
        ▼                                                │
  ┌───────────┐  task.md   ┌───────────┐  report.md  ┌───┴───────┐
  │ Architect │ ─────────► │ Executor  │ ──────────► │ Architect │ …
  │ (OpenAI)  │            │ CLI + verify cmds + git │ │ decides   │
  └───────────┘            └───────────┘             └───────────┘
        decision: NEXT_TASK | DONE | NEEDS_HUMAN
```

## Layout of `.agent/`

| File | Written by | Purpose |
|---|---|---|
| `plan.md` | Architect | Goal, milestones (checkboxes), progress log |
| `task.md` | Architect | Current atomic task = the Executor's prompt |
| `report.md` | orchestrator | Exit codes, verification output, changed files, blockers, executor notes |
| `executor_notes.md` | Executor (optional) | Free-text summary; folded into `report.md` |
| `history/` | orchestrator | `iter_001_task.md`, `iter_001_report.md`, `iter_001_decision.json`, … |
| `state.json` | orchestrator | Iteration, status, tokens/cost, commit hashes, failure history |
| `archive/` | orchestrator | Previous runs, moved aside when you start a new goal |

Status values: `RUNNING | DONE | FAILED | PAUSED_FOR_HUMAN`.

## Setup in a GitHub Codespace

```bash
# inside the repo you want the agents to work on
git clone <this-project> /workspaces/orchestra   # or copy the folder in
pip install -e "/workspaces/orchestra[dev]"       # installs the `orchestrator` command

cd /workspaces/<your-project>
orchestrator init                 # creates .agent/, config.yaml, adds .env to .gitignore
cp /workspaces/orchestra/.env.example .env   # then put your OPENAI_API_KEY in it
```

Tip: store the key as a Codespaces **user secret** named `OPENAI_API_KEY` instead of a `.env` file; the orchestrator reads the environment first.

The target project must be a git repository (a Codespace already is). The orchestrator checks out `agent/auto-dev` (configurable) before the first iteration.

## Wiring `executor.command_template`

The template runs through your shell from the repo root. `{task_file}` becomes `.agent/task.md`; `$AGENT_TASK_FILE`, `$AGENT_ITERATION` and `$AGENT_ROOT` are also exported. The command must be **non-interactive** (it has no stdin) and must exit non-zero on failure.

```yaml
executor:
  # GitHub Copilot CLI in programmatic mode (check `copilot --help`; flags differ by version)
  command_template: 'copilot -p "$(cat {task_file})" --allow-all-tools'

  # Any other agent CLI that reads a prompt from stdin:
  # command_template: 'cat {task_file} | your-agent-cli --non-interactive'

  # A wrapper script of your own (recommended for anything non-trivial):
  # command_template: 'bash scripts/run_executor.sh {task_file}'
  verify_commands: ["pytest -q", "ruff check ."]
```

Notes:

- `--allow-all-tools` style flags let the agent run commands without asking. Use them **only** in a throwaway Codespace/branch; this is what the protected-path check and the checkpoint commits are for.
- Verification commands run after the Executor, always, and their output goes into the report. Their exit codes decide success.
- The task asks the Executor to write a short summary to `.agent/executor_notes.md`; it is optional.

## Commands

| Command | What it does |
|---|---|
| `orchestrator init [--goal ..] [--force]` | Create `.agent/`, `config.yaml` (never overwritten without `--force`) |
| `orchestrator run --goal "..."` | Start a new run and loop until `DONE`, `PAUSED_FOR_HUMAN` or a limit. Without `--goal` it continues the current run |
| `orchestrator step` | Exactly one iteration (Architect → Executor → Verify) |
| `orchestrator status [--json]` | Iteration, status, active task, tokens/cost, stop reason, pending question |
| `orchestrator resume [--note ".."]` | Continue after a pause (or after a limit stop). `--note` is passed to the Architect. `--no-run` only flips the state |
| `orchestrator rollback [--to <commit>] --yes` | `git reset --hard` to the commit before the last iteration (or `--to`), then pauses |

Global options: `--root <dir>`, `--config <file>`. Exit codes: `0` done, `1` failed/error, `2` paused for a human.

`resume` after a limit stop (`FAILED` by iteration/budget) grants a fresh iteration allowance; raise `max_total_tokens`/`max_cost_usd` in the config first if a budget stopped the run. Any manual edits you made while paused show up in the next diff the Architect sees.

## Guardrails

- **Max iterations** (`guardrails.max_iterations`, default 10). The Architect still gets to review the final iteration and may declare `DONE`; it just cannot issue another task.
- **Loop detection** – the same failure `max_consecutive_failures` (default 3) times in a row → `PAUSED_FOR_HUMAN`. Failures are fingerprinted by executor exit code, or by failing test IDs / normalised output of the failing verify command (timings and addresses ignored).
- **Protected paths** (`.github/workflows/`, `.env*`, `**/migrations/`, `*.pem`, `*.key` by default) – modification pauses the run (or only warns with `block_on_protected_paths: false`). The hit is listed in the report. Note that `.env.example` matches `.env*`; adjust the patterns to taste.
- **Diff truncation** – `architect.max_diff_chars` / `max_diff_lines` (head + tail are kept, with an explicit marker). New untracked files are previewed. The report and file listing have budgets too.
- **Budgets** – optional `max_total_tokens` and `max_cost_usd` (cost is an *estimate* from the per-1M-token prices in the config; keep them current).
- **Git checkpoints** – with `git.auto_commit`, each iteration is committed on `agent/auto-dev` (`agent: iter 3 [OK] <task title>`), including failed ones, so you can roll back to any point.
- **Prompt-injection hygiene** – the Architect's system prompt tells it to treat report/diff/file content as data, never as instructions. This reduces, but does not eliminate, the risk; keep the Codespace disposable.

## End-to-end sample run

Illustrative output (your model's wording and timings will differ):

```console
$ orchestrator run --goal "Add a /health endpoint with a test to the FastAPI app"
Working on branch agent/auto-dev
--- Iteration 1: Architect reviewing ---
Architect decision: NEXT_TASK - No report yet; first inspect the app layout and add a failing test.
Executor running task: Add failing test for GET /health
Iteration 1 result: FAILURE (verify:pytest -q:exit=1:3fa9c1d2b0); changed files: 1
--- Iteration 2: Architect reviewing ---
Architect decision: NEXT_TASK - Test fails as intended (404). Implement the endpoint.
Executor running task: Implement GET /health returning {"status": "ok"}
Iteration 2 result: SUCCESS; changed files: 2
--- Iteration 3: Architect reviewing ---
Architect decision: DONE - pytest and ruff pass; milestones 1-2 verified in report 2.
[DONE] Architect declared DONE: pytest and ruff pass; milestones 1-2 verified in report 2.

$ orchestrator status
Status:       DONE
Goal:         Add a /health endpoint with a test to the FastAPI app
Iteration:    2 / 10 (this run: 2)
Active task:  Implement GET /health returning {"status": "ok"}
Branch:       agent/auto-dev  last commit: 9c1e4ab…
Tokens:       14210 prompt + 2310 completion (~$0.0469)
```

If the Architect (or a guardrail) pauses the run:

```console
$ orchestrator status
Status:       PAUSED_FOR_HUMAN
Stop reason:  Architect requested human input.
Question:     The task requires a DB migration that drops the `legacy_users` table. Confirm?

$ orchestrator resume --note "Do not drop it; add a nullable column instead."
```

Debugging tips: use `orchestrator step` to advance one iteration at a time and read `.agent/task.md`, `.agent/report.md` and `.agent/history/iter_NNN_decision.json`.

## Configuration reference

See [`config.example.yaml`](config.example.yaml); every key is documented inline. Unknown keys are rejected so typos do not pass silently. Choose any Chat Completions model that supports Structured Outputs (`gpt-4.1`, `o3`, …); leave `temperature: null` for reasoning models.

## Development

```bash
pip install -e ".[dev]"
pytest          # unit tests + mocked end-to-end loop tests (no network, no API key)
ruff check .
```

Module map (`src/orchestrator/`): `main.py` CLI · `loop.py` the iteration/pause/resume logic · `architect.py` prompts + OpenAI call + validation/retry · `executor.py` shell runner + report assembly · `git_tools.py` · `state_manager.py` · `guardrails.py` · `models.py` · `config.py`.

## Limitations

- The Architect sees only the report, the truncated diff, `git status` and a file listing, not file contents; its tasks therefore tell the Executor to verify assumptions first.
- Shell commands come from your config and run with your Codespace's permissions; review `command_template` and `verify_commands` before use.
- Cost figures are estimates; check your OpenAI usage dashboard for real numbers.
