"""Safety checks: iteration/budget limits, protected paths, repeated-failure detection."""

from __future__ import annotations

import fnmatch
import hashlib
import re
from typing import Iterable, Optional

from .config import GuardrailsConfig
from .models import CommandResult, State

_TIMING_RE = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds)\b")
_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_FAILED_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+)", re.MULTILINE)


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", errors="replace")).hexdigest()[:10]


def _normalize_tail(text: str, lines: int = 15) -> str:
    tail = text.strip().splitlines()[-lines:]
    out = []
    for line in tail:
        line = _TIMING_RE.sub("<t>", line)
        line = _HEX_RE.sub("<hex>", line)
        out.append(line.strip())
    return "\n".join(out)


def compute_failure_signature(
    executor: CommandResult, verifications: Iterable[CommandResult]
) -> Optional[str]:
    """Stable fingerprint of a failure so identical failures can be detected. None = success."""
    if executor.timed_out:
        return "executor:timeout"
    if not executor.ok:
        return f"executor:exit={executor.exit_code}"
    for v in verifications:
        if v.ok:
            continue
        if v.timed_out:
            return f"verify:{v.command}:timeout"
        failed_ids = sorted(set(_FAILED_RE.findall(v.output_tail)))
        body = "\n".join(failed_ids) if failed_ids else _normalize_tail(v.output_tail)
        return f"verify:{v.command}:exit={v.exit_code}:{_digest(body)}"
    return None


def detect_repeated_failure(history: list[str], threshold: int) -> Optional[str]:
    """Return the repeated signature if the last `threshold` entries are identical failures."""
    if threshold < 2 or len(history) < threshold:
        return None
    window = history[-threshold:]
    if window[0] and all(sig == window[0] for sig in window):
        return window[0]
    return None


def _matches(path: str, pattern: str) -> bool:
    p = path.replace("\\", "/").removeprefix("./")
    pat = pattern.replace("\\", "/")
    if pat.endswith("/**"):
        pat = pat[:-3] + "/"
    if pat.endswith("/"):
        prefix = pat[:-1]
        if prefix.startswith("**/"):
            return f"/{prefix[3:]}/" in f"/{p}"
        return p.startswith(prefix + "/")
    if pat.startswith("**/"):
        pat = pat[3:]
    if "/" not in pat:
        return fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], pat) or fnmatch.fnmatchcase(p, pat)
    return fnmatch.fnmatchcase(p, pat)


def find_protected_paths(paths: Iterable[str], patterns: Iterable[str]) -> list[str]:
    pats = list(patterns)
    return sorted({p for p in paths if any(_matches(p, pat) for pat in pats)})


def check_budget(state: State, cfg: GuardrailsConfig) -> Optional[str]:
    if cfg.max_total_tokens is not None and state.total_tokens >= cfg.max_total_tokens:
        return f"Token budget exhausted ({state.total_tokens} >= {cfg.max_total_tokens} tokens)."
    if cfg.max_cost_usd is not None and state.estimated_cost_usd >= cfg.max_cost_usd:
        return (
            f"Cost budget exhausted (~${state.estimated_cost_usd:.2f} >= ${cfg.max_cost_usd:.2f})."
        )
    return None


def check_iteration_limit(state: State, cfg: GuardrailsConfig) -> Optional[str]:
    if state.iterations_this_run >= cfg.max_iterations:
        return (
            f"Reached max_iterations ({cfg.max_iterations}) without the Architect declaring DONE."
        )
    return None
