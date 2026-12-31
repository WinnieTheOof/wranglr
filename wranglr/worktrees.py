"""Private, detached checkouts for delegated workers. Never merge or force removal."""

import asyncio
import os
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .providers import ProviderError


def _managed_dir() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return (state / "wranglr/worktrees").resolve()


def _git_raw(cwd: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    try:
        result = subprocess.run(
            ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", *args],
            cwd=cwd, env=env,
            input=input_bytes,
            stdin=None if input_bytes is not None else subprocess.DEVNULL,
            capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"Git {args[0]} timed out.") from exc
    except OSError as exc:
        raise ProviderError(f"Could not run Git in {cwd}: {exc}") from exc
    if result.returncode:
        reason = result.stderr.decode(errors="replace").strip()[-400:]
        raise ProviderError(reason or f"Git {args[0]} failed ({result.returncode}).")
    return result.stdout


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


def _registered_worktrees(repo: Path) -> set[Path]:
    raw = _git(repo, "worktree", "list", "--porcelain")
    paths: set[Path] = set()
    for line in raw.splitlines():
        if line.startswith("worktree "):
            paths.add(Path(line[len("worktree "):]).resolve())
    return paths


def _managed_root(project: Path, worktree_path: Path) -> tuple[Path, Path]:
    """Verify worktree_path is a live, Wranglr-managed child worktree of project."""
    try:
        repo = Path(_git(project.resolve(), "rev-parse", "--show-toplevel")).resolve()
    except ProviderError as exc:
        raise ValueError(f"Project is not a Git repository. {exc}") from exc
    if not worktree_path.exists():
        raise ValueError("Worker checkout no longer exists on disk.")
    try:
        wt_root = Path(_git(worktree_path.resolve(), "rev-parse", "--show-toplevel")).resolve()
    except ProviderError as exc:
        raise ValueError(f"Worker checkout is not a valid Git worktree. {exc}") from exc
    if wt_root == repo:
        raise ValueError("Refusing to operate on the main project repository.")
    managed = _managed_dir()
    if not wt_root.is_relative_to(managed):
        raise ValueError("Refusing to touch a worktree outside Wranglr's managed directory.")
    if wt_root not in _registered_worktrees(repo):
        raise ValueError("Checkout is not registered as a worktree of this project.")
    return repo, wt_root


def describe_all(project) -> str:
    """List retained worker checkouts across turns for this project."""
    rows: list[str] = []
    for turn in reversed(project.turns):
        for idx, job in enumerate(turn.assignments, 1):
            if not job.worktree:
                continue
            wt_path = Path(job.worktree)
            if wt_path.exists():
                try:
                    status = _git(wt_path, "status", "--porcelain", "--untracked-files=normal")
                    changed = len(status.splitlines()) if status else 0
                    detail = f"{changed} changed file{'s' if changed != 1 else ''}" if changed else "committed changes"
                except ProviderError:
                    detail = "inspect manually"
            else:
                detail = "missing on disk"
            rows.append(f"#{turn.id} {idx}  ·  @{job.provider}  ·  {job.title}  ({detail})\n    {job.worktree}")
    if not rows:
        return "No retained worker checkouts.\nTurn on F4 → Isolate workers to run workers in separate Git worktrees."
    rows.extend([
        "",
        "Commands: /diff #id N  ·  /nvim #id N  ·  /apply #id N  ·  /discard #id N",
    ])
    return "\n".join(rows)


def apply_worktree(project: Path, worktree_path: Path) -> str:
    """Safely apply a retained managed worker checkout's changes onto a clean main repo and remove it."""
    repo, wt_root = _managed_root(project, worktree_path)
    try:
        if _git(repo, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
            raise ValueError("Main repository has uncommitted changes. Commit, stash, or /checkpoint before /apply.")
        repo_head = _git(repo, "rev-parse", "--verify", "HEAD^{commit}")
        wt_head = _git(wt_root, "rev-parse", "--verify", "HEAD^{commit}")
        base = _git(repo, "merge-base", repo_head, wt_head)
        patch = _git_raw(wt_root, "diff", "--binary", base)
        raw_untracked = _git_raw(wt_root, "ls-files", "--others", "--exclude-standard", "-z")
        untracked = [p for p in raw_untracked.decode("utf-8", "surrogateescape").split("\0") if p]
    except ProviderError as exc:
        raise ValueError(str(exc)) from exc

    if not patch and not untracked:
        try:
            _git(repo, "worktree", "remove", "--force", str(wt_root))
        except ProviderError as exc:
            raise ValueError(str(exc)) from exc
        return "Worker checkout had no changes to apply and was removed."

    # Validate untracked paths before modifying anything in the main repository.
    for rel in untracked:
        src = wt_root / rel
        if src.is_symlink():
            raise ValueError(f"Refusing to copy symlinked untracked file: {rel}")
        if not src.is_file():
            raise ValueError(f"Refusing to copy non-file untracked path: {rel}")
        if not src.resolve().is_relative_to(wt_root):
            raise ValueError(f"Refusing to copy path outside worktree: {rel}")
        dest = repo / rel
        if dest.exists() or dest.is_symlink():
            raise ValueError(f"Untracked file already exists in main project: {rel}")

    # Refresh Git's stat cache so recently touched clean files do not trigger racy-index apply errors.
    try:
        _git(repo, "update-index", "-q", "--refresh")
    except ProviderError:
        pass

    # Pre-check patch cleanly before writing anything.
    if patch:
        try:
            _git_raw(repo, "apply", "--check", "--3way", input_bytes=patch)
        except ProviderError as exc:
            raise ValueError(f"Worker patch does not apply cleanly: {exc}") from exc
        try:
            _git_raw(repo, "apply", "--3way", input_bytes=patch)
        except ProviderError as exc:
            raise ValueError(f"Failed applying worker patch: {exc}") from exc

    for rel in untracked:
        src = wt_root / rel
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

    try:
        _git(repo, "worktree", "remove", "--force", str(wt_root))
    except ProviderError as exc:
        return f"Applied worker changes to {repo.name}, but could not remove checkout: {exc}"
    return f"Applied worker changes into {repo.name} and removed checkout. Review with /diff."


def discard_worktree(project: Path, worktree_path: Path) -> str:
    """Safely remove a retained Wranglr-managed worker checkout."""
    if not worktree_path.exists():
        try:
            repo = Path(_git(project.resolve(), "rev-parse", "--show-toplevel")).resolve()
            _git(repo, "worktree", "prune")
        except ProviderError:
            pass
        return "Cleared missing worker checkout entry."
    repo, wt_root = _managed_root(project, worktree_path)
    try:
        _git(repo, "worktree", "remove", "--force", str(wt_root))
    except ProviderError as exc:
        raise ValueError(f"Could not remove worker checkout: {exc}") from exc
    return f"Discarded worker checkout {wt_root.name}."
