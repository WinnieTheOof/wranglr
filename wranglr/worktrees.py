"""Private, detached checkouts for delegated workers. Never merge or force removal."""

import asyncio
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .providers import ProviderError


@dataclass(frozen=True)
class Worktree:
    path: Path       # Project directory, possibly below the checkout root
    root: Path
    source: Path
    base: str
    identity: tuple[int, int]
    gitfile: bytes


def _git(cwd: Path, *args: str) -> str:
    # Wranglr may itself have been launched by a Git hook in a different repo.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"Git {args[0]} timed out.") from exc
    except OSError as exc:
        raise ProviderError(f"Could not run Git in {cwd}: {exc}") from exc
    if result.returncode:
        reason = result.stderr.decode(errors="replace").strip()[-400:]
        raise ProviderError(reason or f"Git {args[0]} failed ({result.returncode}).")
    return os.fsdecode(result.stdout).removesuffix("\n")


def _identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    return info.st_dev, info.st_ino


def _prepare(project: Path) -> Worktree:
    project = project.resolve()
    try:
        repo = Path(_git(project, "rev-parse", "--show-toplevel")).resolve()
        base = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
    except ProviderError as exc:
        raise ProviderError(f"Worker isolation needs a Git checkout with a commit. {exc}") from exc
    if _git(repo, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        raise ProviderError("Worker isolation needs a clean checkout. Commit or stash changes, "
                            "including untracked files, or turn off isolation.")

    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    directory = (state / "wranglr/worktrees").resolve()
    if directory.is_relative_to(repo):
        raise ProviderError("Set XDG_STATE_HOME outside the repository to isolate workers.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(dir=directory, prefix="worker-"))
    try:
        _git(repo, "worktree", "add", "--detach", "--quiet", str(root), base)
        path = root / project.relative_to(repo)
        tree = Worktree(path, root, repo, base, _identity(root), (root / ".git").read_bytes())
    except (OSError, ProviderError, ValueError) as exc:
        try:
            root.rmdir()  # Only an empty directory from a failed add.
        except OSError:
            pass
        raise ProviderError(f"Could not create worker checkout at {root}. {exc}") from exc
    if not path.is_dir() or path.resolve() != path:
        note = _finish(tree)
        raise ProviderError(f"Project directory missing in the checked out commit. {note}".strip())
    return tree


def _finish(tree: Worktree) -> str:
    root = tree.root
    where = shlex.quote(str(root))
    try:
        # A renamed, replaced or moved checkout may now belong to someone else.
        gitfile = root / ".git"
        if (root.resolve() != root or _identity(root) != tree.identity or gitfile.is_symlink()
                or gitfile.read_bytes() != tree.gitfile):
            return f"Worker checkout identity changed. Inspect {where} manually."

        # Require the original detached HEAD and no staged, untracked or ignored
        # files. Git's own remove check alone can discard ignored worker output.
        status = _git(root, "status", "--porcelain=v2", "--branch", "--ignored=matching",
                      "--untracked-files=normal", "--ignore-submodules=none")
        clean = f"# branch.oid {tree.base}\n# branch.head (detached)"
        if status == clean:
            _git(tree.source, "worktree", "remove", str(root))
            return ""
        head = _git(root, "rev-parse", "--verify", "HEAD")
        guidance = f"Worker checkout retained. Review: git -C {where} status --short --ignored"
        if head != tree.base:
            guidance += f"\nReview commits: git -C {where} log --oneline {tree.base}..{head}"
        return guidance + "\nCommit any wanted edits there and cherry-pick reviewed commits into the project."
    except (OSError, ProviderError) as exc:
        return f"Could not clean up worker checkout {where}. Inspect manually. {exc}"


async def prepare(project: Path) -> Worktree:
    """Create a checkout away from the event loop, even for large repositories."""
    task = asyncio.create_task(asyncio.to_thread(_prepare, project))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # A running background checkout cannot be cancelled by cancelling its awaiter.
        try:
            await finish(await task)
        except (OSError, ProviderError):
            pass
        raise
    except OSError as exc:
        raise ProviderError(f"Could not prepare worker checkout. {exc}") from exc


async def finish(tree: Worktree) -> str:
    """Return review instructions if retained, or an empty string after safe cleanup."""
    return await asyncio.to_thread(_finish, tree)
