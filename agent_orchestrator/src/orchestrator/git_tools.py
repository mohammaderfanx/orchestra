"""Thin, dependency-free wrappers around the git CLI."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterable, Optional

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
AGENT_EXCLUDE = ":(exclude).agent"


class GitError(RuntimeError):
    pass


def truncate_text(text: str, max_chars: int, max_lines: Optional[int] = None) -> str:
    """Truncate keeping head (~70%) and tail (~30%) with an explicit marker."""
    original_len = len(text)
    if max_lines is not None:
        lines = text.splitlines()
        if len(lines) > max_lines:
            head_n = int(max_lines * 0.7)
            tail_n = max_lines - head_n
            omitted = len(lines) - head_n - tail_n
            lines = lines[:head_n] + [f"[... {omitted} lines truncated ...]"] + lines[-tail_n:]
            text = "\n".join(lines)
    if len(text) > max_chars:
        head = int(max_chars * 0.7)
        tail = max_chars - head
        text = f"{text[:head]}\n[... {len(text) - head - tail} chars truncated ...]\n{text[-tail:]}"
    if text != "" and original_len != len(text) and not text.endswith("\n"):
        text += "\n"
    return text


class GitRepo:
    def __init__(self, root: Path):
        self.root = Path(root)

    # ------------------------------------------------------------------ plumbing
    def _run(
        self,
        *args: str,
        check: bool = True,
        ok_codes: Iterable[int] = (0,),
        input_text: Optional[str] = None,
    ) -> str:
        cmd = ["git", "-c", "core.quotepath=false", *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=self.root,
                capture_output=True,
                text=True,
                errors="replace",
                input=input_text,
            )
        except FileNotFoundError as exc:
            raise GitError("git executable not found") from exc
        if check and proc.returncode not in tuple(ok_codes):
            raise GitError(
                f"`git {' '.join(args)}` failed ({proc.returncode}): {proc.stderr.strip()}"
            )
        return proc.stdout

    def is_repo(self) -> bool:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "true"

    def head(self) -> Optional[str]:
        out = self._run("rev-parse", "--verify", "-q", "HEAD", check=False).strip()
        return out or None

    def current_branch(self) -> Optional[str]:
        out = self._run("rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
        return out if out and out != "HEAD" else None

    # ------------------------------------------------------------------ inspection
    def status_short(self) -> str:
        return self._run("status", "--short", "--", ".", AGENT_EXCLUDE)

    def tracked_files(self, limit: int = 300) -> list[str]:
        out = self._run("ls-files", "--cached", "--others", "--exclude-standard", check=False)
        files = [f for f in out.splitlines() if f and not f.startswith(".agent/")]
        return files[:limit] if limit else []

    def untracked_files(self) -> list[str]:
        out = self._run("ls-files", "--others", "--exclude-standard", check=False)
        return [f for f in out.splitlines() if f and not f.startswith(".agent/")]

    def changed_files_since(self, base: Optional[str]) -> list[str]:
        base = base or EMPTY_TREE
        out = self._run("diff", "--name-only", base, "--", ".", AGENT_EXCLUDE, check=False)
        files = {f for f in out.splitlines() if f}
        files.update(self.untracked_files())
        return sorted(files)

    def diff_stat_since(self, base: Optional[str]) -> str:
        base = base or EMPTY_TREE
        return self._run("diff", "--stat", base, "--", ".", AGENT_EXCLUDE, check=False)

    def diff_since(
        self,
        base: Optional[str],
        max_chars: int = 12000,
        max_lines: int = 400,
        untracked_preview_lines: int = 60,
    ) -> str:
        """Diff of the working tree vs `base` (tracked files) plus untracked file previews."""
        base = base or EMPTY_TREE
        parts = [self._run("diff", base, "--", ".", AGENT_EXCLUDE, check=False)]
        for path in self.untracked_files()[:20]:
            preview = self._run(
                "diff", "--no-index", "--", "/dev/null", path, check=False, ok_codes=(0, 1)
            )
            plines = preview.splitlines()
            if len(plines) > untracked_preview_lines:
                plines = plines[:untracked_preview_lines] + ["[... untracked file truncated ...]"]
            parts.append("\n".join(plines) + "\n")
        return truncate_text("".join(parts), max_chars, max_lines)

    # ------------------------------------------------------------------ mutation
    def ensure_branch(self, name: str) -> str:
        current = self.current_branch()
        if current == name:
            return name
        exists = self._run("rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False).strip()
        if exists:
            self._run("checkout", name)
        else:
            self._run("checkout", "-b", name)
        return name

    def _identity_args(self) -> list[str]:
        name = self._run("config", "user.name", check=False).strip()
        email = self._run("config", "user.email", check=False).strip()
        args: list[str] = []
        if not name:
            args += ["-c", "user.name=agent-orchestrator"]
        if not email:
            args += ["-c", "user.email=agent-orchestrator@localhost"]
        return args

    def checkpoint(self, message: str, no_verify: bool = True) -> Optional[str]:
        """Stage everything and commit. Returns the new HEAD hash, or None if nothing changed."""
        self._run("add", "-A")
        dirty = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=self.root).returncode
        if dirty == 0:
            return None
        args = [*self._identity_args(), "commit", "-m", message]
        if no_verify:
            args.append("--no-verify")
        self._run(*args)
        return self.head()

    def rollback_to(self, commit: str) -> None:
        """Hard reset the working tree to `commit` (destructive)."""
        self._run("reset", "--hard", commit)
