from __future__ import annotations

from dataclasses import dataclass
import os
import pathlib
import re
import selectors
import shutil
import subprocess
import tempfile
import time

__all__ = ["snapshot", "open_nvim"]

MAX_DIFF_BYTES = 256 * 1024
MAX_DIFF_LINES = 4000
MAX_UNTRACKED_BYTES = 128 * 1024
MAX_UNTRACKED_FILES = 200
MAX_CONTROL_OUTPUT_BYTES = 16 * 1024
MAX_STDERR_BYTES = 8 * 1024
DEFAULT_GIT_TIMEOUT = 15.0

_GIT_BASE_ARGS = (
    "--no-pager",
    "-c",
    "core.pager=cat",
    "-c",
    "color.ui=never",
    "-c",
    "diff.external=",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "core.fsmonitor=false",
)

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x9d[^\x07\x9c\x1b]*(?:\x07|\x9c|\x1b\\)?"
    r"|\x1b[PX^_][^\x1b]*(?:\x1b\\)?"
    r"|[\x90\x98\x9e\x9f][^\x9c\x1b]*(?:\x9c|\x1b\\)?"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
    r"|\x1b[ -/]+[@-~]"
)

_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)

_NVIM_STRIPPED_ENV_KEYS = frozenset(
    {"VIMINIT", "EXINIT", "MYVIMRC", "NVIM_APPNAME"}
)


@dataclass(frozen=True)
class _GitResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    truncated: bool


def _sanitize_text(text: str) -> str:
    text = text.replace("\r\n", "\n")
    text = _ANSI_ESCAPE_RE.sub("", text)
    return _CONTROL_AND_BIDI_RE.sub("", text)


def _sanitize_filename(name: str) -> str:
    cleaned = _sanitize_text(name)
    return cleaned.replace("\n", "\\n").replace("\t", "\\t")


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["PAGER"] = "cat"
    env["LC_ALL"] = "C"
    return env


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def _run_git(
    git_bin: str,
    repo_path: str,
    git_args: list[str],
    *,
    max_stdout_bytes: int,
    timeout: float | None = None,
) -> _GitResult:
    effective_timeout = DEFAULT_GIT_TIMEOUT if timeout is None else timeout
    cmd = [git_bin, *_GIT_BASE_ARGS, "-C", repo_path, *git_args]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_git_env(),
            bufsize=0,
        )
    except OSError as exc:
        raise ValueError("git is not available") from exc

    stdout_chunks: list[bytes] = []
    stdout_len = 0
    stderr_chunks: list[bytes] = []
    stderr_len = 0
    truncated = False
    deadline = time.monotonic() + effective_timeout

    try:
        assert proc.stdout is not None and proc.stderr is not None
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
            selector.register(proc.stderr, selectors.EVENT_READ, data="stderr")
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError("git command timed out")
                events = selector.select(timeout=remaining)
                if not events:
                    raise ValueError("git command timed out")
                hit_limit = False
                for key, _ in events:
                    chunk = os.read(key.fd, 16384)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "stdout":
                        if stdout_len + len(chunk) > max_stdout_bytes:
                            keep = max_stdout_bytes - stdout_len
                            if keep > 0:
                                stdout_chunks.append(chunk[:keep])
                                stdout_len += keep
                            truncated = True
                            hit_limit = True
                            break
                        stdout_chunks.append(chunk)
                        stdout_len += len(chunk)
                    else:
                        if stderr_len < MAX_STDERR_BYTES:
                            keep = MAX_STDERR_BYTES - stderr_len
                            stderr_chunks.append(chunk[:keep])
                            stderr_len += min(len(chunk), keep)
                if hit_limit:
                    break

        proc.stdout.close()
        proc.stderr.close()

        if truncated:
            _terminate_process(proc)
            returncode = 0
        else:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                returncode = proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("git command timed out") from exc

        return _GitResult(
            returncode=returncode,
            stdout=b"".join(stdout_chunks),
            stderr=b"".join(stderr_chunks),
            truncated=truncated,
        )
    finally:
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        if proc.poll() is None:
            _terminate_process(proc)


def _format_git_error(stderr: bytes) -> str:
    text = _sanitize_text(stderr.decode("utf-8", errors="replace")).strip()
    if not text:
        return "git error"
    return text.splitlines()[0]


def snapshot(path: pathlib.Path) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise ValueError("git is not available")

    target = pathlib.Path(path)
    top_res = _run_git(
        git_bin,
        os.fspath(target),
        ["rev-parse", "--show-toplevel"],
        max_stdout_bytes=MAX_CONTROL_OUTPUT_BYTES,
    )
    if top_res.returncode != 0:
        err = _format_git_error(top_res.stderr)
        lowered = err.lower()
        if "not a git repository" in lowered or "must be run in a work tree" in lowered:
            raise ValueError(f"Not a git repository: {target}")
        if "cannot change to" in lowered:
            raise ValueError(f"Repository path is unavailable: {target}")
        raise ValueError(f"Unable to inspect git repository: {err}")

    repo_root = os.fsdecode(top_res.stdout.rstrip(b"\r\n"))
    if not repo_root:
        raise ValueError(f"Not a git repository: {target}")

    head_res = _run_git(
        git_bin,
        repo_root,
        ["rev-parse", "--verify", "--quiet", "HEAD"],
        max_stdout_bytes=MAX_CONTROL_OUTPUT_BYTES,
    )
    if head_res.returncode == 0:
        base_ref = "HEAD"
    else:
        empty_res = _run_git(
            git_bin,
            repo_root,
            ["hash-object", "-t", "tree", "--stdin"],
            max_stdout_bytes=MAX_CONTROL_OUTPUT_BYTES,
        )
        if empty_res.returncode != 0:
            raise ValueError(
                f"Unable to inspect git repository: {_format_git_error(empty_res.stderr)}"
            )
        base_ref = empty_res.stdout.decode("ascii", errors="replace").strip()
        if not base_ref:
            raise ValueError("Unable to determine empty git tree")

    diff_res = _run_git(
        git_bin,
        repo_root,
        ["diff", "--no-ext-diff", "--no-textconv", "--no-color", base_ref, "--"],
        max_stdout_bytes=MAX_DIFF_BYTES,
    )
    if diff_res.returncode != 0:
        raise ValueError(f"git diff failed: {_format_git_error(diff_res.stderr)}")

    diff_text = _sanitize_text(diff_res.stdout.decode("utf-8", errors="replace"))
    diff_truncated = diff_res.truncated
    if diff_truncated and "\n" in diff_text:
        diff_text = diff_text.rsplit("\n", 1)[0] + "\n"

    diff_lines = diff_text.splitlines(keepends=True)
    if len(diff_lines) > MAX_DIFF_LINES:
        diff_text = "".join(diff_lines[:MAX_DIFF_LINES])
        diff_truncated = True

    if diff_truncated:
        if diff_text and not diff_text.endswith("\n"):
            diff_text += "\n"
        diff_text += "# ... diff truncated ...\n"

    ls_res = _run_git(
        git_bin,
        repo_root,
        ["ls-files", "--others", "--exclude-standard", "-z"],
        max_stdout_bytes=MAX_UNTRACKED_BYTES,
    )
    if ls_res.returncode != 0:
        raise ValueError(
            f"git ls-files failed: {_format_git_error(ls_res.stderr)}"
        )

    raw_untracked = ls_res.stdout
    if ls_res.truncated:
        if b"\x00" in raw_untracked:
            raw_untracked = raw_untracked.rsplit(b"\x00", 1)[0]
        else:
            raw_untracked = b""

    untracked_all = [
        _sanitize_filename(entry.decode("utf-8", errors="replace"))
        for entry in raw_untracked.split(b"\x00")
        if entry
    ]

    untracked_truncated = ls_res.truncated
    extra_untracked: int | None = None
    if len(untracked_all) > MAX_UNTRACKED_FILES:
        if not ls_res.truncated:
            extra_untracked = len(untracked_all) - MAX_UNTRACKED_FILES
        untracked = untracked_all[:MAX_UNTRACKED_FILES]
        untracked_truncated = True
    else:
        untracked = untracked_all

    sections: list[str] = []
    if diff_text:
        sections.append(diff_text.rstrip("\n"))

    if untracked or untracked_truncated:
        count_label = f"{len(untracked)}+" if untracked_truncated else str(len(untracked))
        block = [f"# Untracked files ({count_label}):", *(f"  {name}" for name in untracked)]
        if untracked_truncated:
            if extra_untracked is not None:
                block.append(f"  # ... and {extra_untracked} more untracked files")
            else:
                block.append("  # ... untracked file list truncated")
        sections.append("\n".join(block))

    if not sections:
        return "No changes.\n"

    return "\n\n".join(sections) + "\n"


def _nvim_env() -> dict[str, str]:
    return {
        k: v for k, v in os.environ.items() if k not in _NVIM_STRIPPED_ENV_KEYS
    }


def open_nvim(text: str) -> None:
    nvim_bin = shutil.which("nvim")
    if not nvim_bin:
        raise ValueError("Neovim (nvim) is not available")

    try:
        tty = open("/dev/tty", "r+b", buffering=0)
    except OSError as exc:
        raise ValueError("Controlling terminal (/dev/tty) is not available") from exc

    tmp_dir: str | None = None
    try:
        tmp_dir = tempfile.mkdtemp(prefix="wranglr-diff-")
        os.chmod(tmp_dir, 0o700)
        tmp_path = pathlib.Path(tmp_dir) / "view.diff"

        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8", errors="replace")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(text)
        os.chmod(tmp_path, 0o400)

        cmd = [
            nvim_bin,
            "--clean",
            "--noplugin",
            "-n",
            "-R",
            "-i",
            "NONE",
            "--cmd",
            "set nomodeline modelines=0 noswapfile nobackup nowritebackup noundofile laststatus=2",
            "-c",
            "syntax on",
            "-c",
            "setlocal filetype=diff readonly nomodifiable buftype=nofile bufhidden=wipe noswapfile",
            "-c",
            "let &l:statusline = 'Diff [RO] %= Press q to close | %l/%L'",
            "-c",
            "nnoremap <silent> <buffer> q :qa!<CR>",
            "--",
            os.fspath(tmp_path),
        ]

        try:
            subprocess.run(
                cmd,
                stdin=tty,
                stdout=tty,
                stderr=tty,
                env=_nvim_env(),
                shell=False,
                check=False,
            )
        except OSError as exc:
            raise ValueError(f"Failed to launch Neovim: {exc}") from exc
    finally:
        tty.close()
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
