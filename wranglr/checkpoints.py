"""Lightweight, non-intrusive Git safety checkpoints stored under refs/wranglr/checkpoints/."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REF_PREFIX = "refs/wranglr/checkpoints/"
MAX_CHECKPOINTS = 20


@dataclass(frozen=True)
class Checkpoint:
    index: int
    ref: str
    oid: str
    created: str
    label: str


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_AUTHOR_NAME="Wranglr",
        GIT_AUTHOR_EMAIL="wranglr@local",
        GIT_COMMITTER_NAME="Wranglr",
        GIT_COMMITTER_EMAIL="wranglr@local",
    )
    if extra:
        env.update(extra)
    return env


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    try:
        res = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args],
            cwd=cwd,
            env=_git_env(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"Git {args[0]} timed out.") from exc
    except OSError as exc:
        raise ValueError(f"Git is unavailable: {exc}") from exc
    if res.returncode != 0:
        msg = res.stderr.decode(errors="replace").strip()[-300:]
        raise ValueError(msg or f"Git {args[0]} failed ({res.returncode}).")
    return res.stdout


def _repo_root(project_path: Path) -> Path:
    if not project_path.is_dir():
        raise ValueError("Project directory does not exist.")
    root = Path(_git(project_path, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    _git(root, "rev-parse", "--verify", "HEAD^{commit}")
    return root


def _slug(label: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", label.strip().lower()).strip("-")
    return cleaned[:24] or "snapshot"


def create(project_path: Path, label: str = "manual", *, prune: bool = True) -> Checkpoint:
    """Save a snapshot of tracked and untracked non-ignored files without touching HEAD or stash."""
    root = _repo_root(project_path)
    head = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    clean_label = " ".join(label.split())[:80] or "manual"
    with tempfile.TemporaryDirectory(prefix="wranglr-cp-") as tmp:
        index_file = str(Path(tmp) / "index")
        env = {"GIT_INDEX_FILE": index_file}
        _git(root, "read-tree", head, env=env)
        _git(root, "add", "-A", env=env)
        tree = _git(root, "write-tree", env=env).decode().strip()
    oid = _git(root, "commit-tree", tree, "-p", head, "-m", clean_label).decode().strip()
    now_ns = time.time_ns()
    sec, nsec = divmod(now_ns, 1_000_000_000)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(sec))
    uniq = f"{nsec:09d}"
    ref = f"{REF_PREFIX}{stamp}-{uniq}-{_slug(clean_label)}"
    _git(root, "update-ref", ref, oid)
    if prune:
        _prune(root)
    return Checkpoint(1, ref, oid[:10], time.strftime("%Y-%m-%d %H:%M"), clean_label)


def _prune(root: Path) -> None:
    refs = list_checkpoints(root)
    for stale in refs[MAX_CHECKPOINTS:]:
        try:
            _git(root, "update-ref", "-d", stale.ref)
        except ValueError:
            pass


def list_checkpoints(project_path: Path) -> list[Checkpoint]:
    """List saved safety checkpoints for this repository, newest first."""
    root = _repo_root(project_path)
    raw = _git(
        root,
        "for-each-ref",
        "--sort=-creatordate",
        "--sort=-refname",
        "--format=%(refname)%09%(objectname:short)%09%(creatordate:format:%Y-%m-%d %H:%M)%09%(subject)",
        REF_PREFIX,
    ).decode(errors="replace")
    items: list[Checkpoint] = []
    for idx, line in enumerate(raw.splitlines(), 1):
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        items.append(Checkpoint(idx, parts[0], parts[1], parts[2], parts[3]))
    return items


def describe(project_path: Path) -> str:
    """Format saved checkpoints for display in a Wranglr panel."""
    items = list_checkpoints(project_path)
    if not items:
        return "No safety checkpoints yet.\nUse /checkpoint [label] to save one, or /auto N to save one automatically."
    lines = ["Safety checkpoints (newest first)", ""]
    for cp in items:
        lines.append(f"{cp.index}. {cp.created}  ·  {cp.oid}  ·  {cp.label}")
    lines.extend(["", "Use /rollback N to restore working tree files (saves a pre-rollback checkpoint first)."])
    return "\n".join(lines)


def _safe_target(root: Path, rel: str) -> Path | None:
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts or not rel_path.parts:
        return None
    cur = root
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            return None
    if not cur.resolve().is_relative_to(root):
        return None
    return cur / rel_path.parts[-1]


def rollback(project_path: Path, index: int = 1) -> str:
    """Restore working tree files to checkpoint N while preserving HEAD and gitignored files."""
    root = _repo_root(project_path)
    items = list_checkpoints(root)
    if not items or not 1 <= index <= len(items):
        raise ValueError("Choose a checkpoint number from /checkpoints.")
    target = items[index - 1]
    target_oid = _git(root, "rev-parse", "--verify", f"{target.ref}^{{commit}}").decode().strip()
    # Always save current state before rolling back so rollback itself is reversible.
    backup = create(root, f"pre-rollback-{target.oid}", prune=False)

    # Collect paths present in the target snapshot tree.
    cp_files = {
        p for p in _git(root, "ls-tree", "-r", "--name-only", "-z", target_oid).decode("utf-8", "surrogateescape").split("\0")
        if p
    }
    # Current non-ignored files (tracked + untracked).
    tracked_now = {
        p for p in _git(root, "ls-files", "-z").decode("utf-8", "surrogateescape").split("\0")
        if p
    }
    untracked_now = {
        p for p in _git(root, "ls-files", "--others", "--exclude-standard", "-z").decode("utf-8", "surrogateescape").split("\0")
        if p
    }
    to_remove = (tracked_now | untracked_now) - cp_files

    # Restore all files from the checkpoint tree into the working tree.
    if cp_files:
        _git(root, "checkout", target_oid, "--", ".")
    # Remove tracked/untracked non-ignored files that did not exist at the checkpoint.
    for rel in sorted(to_remove, reverse=True):
        candidate = _safe_target(root, rel)
        if candidate is None:
            continue
        if candidate.is_symlink() or candidate.is_file():
            candidate.unlink(missing_ok=True)
            parent = candidate.parent
            while parent != root and parent.is_relative_to(root):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
    # Keep HEAD and leave the index cleanly aligned with HEAD so /diff shows exact changes vs HEAD.
    _git(root, "reset", "--mixed", "HEAD", "--quiet")
    _prune(root)
    return f"Restored checkpoint #{index} ({target.label}, {target.oid}). Saved {backup.oid} before rollback."
