"""Headless CLI adapters. Only local configuration chooses executables and flags."""

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .acp import PermissionHandler, PermissionRequest, run_acp
from .activity import Stream, quota_error

BUILTINS = {
    "codex": ("Codex", "exec", "--json", "--ephemeral", "--color", "never",
              "--skip-git-repo-check", "--sandbox", "workspace-write", "-"),
    "claude": ("Claude", "--print", "--verbose", "--output-format", "stream-json"),
    "agy": ("Agy", "acp", "--sandbox", "--stdio"),
}
TIMEOUT = 15 * 60
MAX_OUTPUT = 2 * 1024 * 1024


class ProviderError(Exception):
    pass


class QuotaExceeded(ProviderError):
    """The CLI explicitly rejected a call because its quota ran out."""


@dataclass(frozen=True)
class Provider:
    label: str
    command: tuple[str, ...] = ()
    streaming: bool = False
    model: str = ""


def extract_command_model(command) -> str:
    args = list(command or ())
    model = ""
    for i, arg in enumerate(args):
        if not isinstance(arg, str):
            continue
        if arg == "--":
            break
        if arg in ("-m", "--model") and i + 1 < len(args):
            candidate = args[i + 1]
            if isinstance(candidate, str) and candidate.strip() and not candidate.startswith("-"):
                model = candidate.strip()
        elif arg.startswith("--model="):
            candidate = arg.split("=", 1)[1].strip()
            if candidate:
                model = candidate
    return model


def short_model(name: str) -> str:
    value = (name or "").strip()
    if not value:
        return ""
    parts = [part for part in value.split("/") if part]
    if not parts:
        return ""
    return re.sub(r"-\d{8}$", "", parts[-1])


def executable(name: str) -> str | None:
    # A stale npm shim can be first on PATH even with a healthy native install.
    candidates = [Path(p) / name for p in os.get_exec_path() if Path(p).is_absolute()]
    if name == "codex":
        candidates.append(Path("/Applications/Codex.app/Contents/Resources/codex"))
    for candidate in dict.fromkeys(candidates):
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        try:
            subprocess.run([str(candidate), "--help" if name == "agy" else "--version"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=4, check=True)
            return str(candidate)
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def discover(config: Path) -> dict[str, Provider]:
    providers = {}
    for key, (label, *flags) in BUILTINS.items():
        binary = executable(key)
        command = (binary, *flags) if binary else ()
        providers[key] = Provider(label, command, streaming=True, model=extract_command_model(command))

    if config.exists():
        entries = tomllib.loads(config.read_text()).get("providers", {})
        if not isinstance(entries, dict):
            raise ValueError("Expected [providers.name] sections in providers.toml")
        for key, entry in entries.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", key) or not isinstance(entry, dict):
                raise ValueError(f"Invalid provider section {key!r}")
            argv = entry.get("command")
            label = entry.get("label", key.capitalize())
            if (not isinstance(label, str) or not label.strip() or not isinstance(argv, list)
                    or not argv or not all(isinstance(s, str) for s in argv)
                    or not argv[0] or argv[0] == "{prompt}"):
                raise ValueError(f"Expected a label and non-empty command array for {key}")
            model = entry.get("model", "")
            if not isinstance(model, str):
                raise ValueError(f"Expected a string model for {key}")
            model = model.strip() or extract_command_model(argv)
            binary = shutil.which(os.path.expanduser(argv[0]))
            providers[key] = Provider(label, (os.path.abspath(binary), *argv[1:]) if binary else (),
                                      model=model)
    return providers


async def _read(stream: asyncio.StreamReader) -> str:
    data = bytearray()
    while chunk := await stream.read(65536):
        data += chunk
        if len(data) > MAX_OUTPUT:
            raise ProviderError("CLI output exceeded 2 MiB. Try a smaller task.")
    return data.decode(errors="replace").strip()


async def _stop(proc: asyncio.subprocess.Process) -> None:
    # Each invocation has its own process group, including child tools.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        await asyncio.sleep(0.25)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Drain buffered data after a cancelled or over-limit read so asyncio can
    # resume paused pipes, receive EOF and release the subprocess transport.
    await asyncio.gather(proc.stdout.read(), proc.stderr.read(), proc.wait())


def _agy_hint(message: str) -> str:
    if re.search(r"authenticat(?:ion required|e|ion failed)|not logged in|sign in|invalid_grant", message, re.I):
        return "Run agy login in a terminal, then retry."
    if re.search(r"sandbox|bubblewrap|bwrap|operation not permitted", message, re.I):
        return "Check agy --sandbox in a terminal on this machine."
    if re.search(r"unknown (?:flag|command)|flag provided but not defined|input-format|\bacp\b", message, re.I):
        return "Update Antigravity CLI to a version with acp support."
    return ""


async def run_cli(provider: Provider, prompt: str, cwd: Path, *,
                  activity: Callable[[str], None] = lambda _: None,
                  usage: Callable[[dict], None] = lambda _: None,
                  model: Callable[[str], None] = lambda _: None,
                  permit: PermissionHandler | None = None,
                  isolated: bool = False) -> str:
    if not provider.command:
        raise ProviderError(f"{provider.label} is unavailable. Check your PATH or switch with Ctrl+P.")
    argv = [prompt if arg == "{prompt}" else arg for arg in provider.command]
    acp = provider.streaming and len(provider.command) > 1 and provider.command[1] == "acp"
    agy_stream = provider.streaming and "--input-format" in provider.command
    agy = acp or agy_stream
    use_stdin = acp or "{prompt}" not in provider.command

    def failure(message: str) -> ProviderError:
        hint = _agy_hint(message) if agy else ""
        return ProviderError(f"{provider.label} {message} {hint}".strip())

    async def write_prompt() -> None:
        if use_stdin:
            try:
                # Keep the prompt out of argv and below Linux's per-argument size limit.
                data = (json.dumps({"event": "user", "message": {"content": prompt}},
                                   ensure_ascii=False) + "\n") if agy_stream else prompt
                proc.stdin.write(data.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    env = dict(os.environ, PWD=str(cwd))
    if isolated:
        # A caller launched from a Git hook can still point Git at the parent
        # checkout despite the worker having its own current directory.
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"):
            env.pop(key, None)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, start_new_session=True, limit=MAX_OUTPUT,
            stdin=asyncio.subprocess.PIPE if use_stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise ProviderError(f"Could not start {provider.label}: {exc}") from exc
    if acp:
        try:
            async with asyncio.timeout(TIMEOUT):
                return await run_acp(
                    proc, prompt, cwd,
                    label=provider.label, max_output=MAX_OUTPUT,
                    failure=failure, quota_exc=QuotaExceeded, stop=_stop,
                    activity=activity, model=model, permit=permit,
                )
        except TimeoutError as exc:
            raise ProviderError(f"{provider.label} timed out after {TIMEOUT // 60} minutes.") from exc
    async def output() -> str:
        if not provider.streaming:
            return await _read(proc.stdout)
        try:
            return await Stream(activity, usage, model).read(proc.stdout)
        except (ValueError, TypeError, AttributeError) as exc:
            if quota_error(str(exc)):
                raise QuotaExceeded(f"{provider.label} usage limit reached.") from exc
            raise failure(f"stream error: {exc}") from exc

    tasks = [asyncio.create_task(op) for op in (
        output(), _read(proc.stderr), write_prompt(), proc.wait()
    )]
    try:
        async with asyncio.timeout(TIMEOUT):
            stdout, stderr, _, code = await asyncio.gather(*tasks)
    except BaseException as exc:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _stop(proc)
        if isinstance(exc, TimeoutError):
            raise ProviderError(f"{provider.label} timed out after {TIMEOUT // 60} minutes.") from exc
        raise

    if code != 0 or not stdout:
        reason = f"exited {code}" if code else "returned no text"
        if quota_error(stderr) or (code and quota_error(stdout)):
            raise QuotaExceeded(f"{provider.label} usage limit reached.")
        detail = (stderr or stdout)[-600:]
        if agy and not detail:
            detail = "No final response. Check agy login and run wranglr --doctor agy."
        raise failure(f"{reason}. {detail}".strip())
    return stdout
