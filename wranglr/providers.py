"""Headless CLI adapters. Only local configuration chooses executables and flags."""

import asyncio
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from .acp import ACPConnection, PermissionHandler, needs_interactive_permission
from .activity import Stream, quota_error
from .openai_http import run_openai, validate_endpoint
from .rpc import ClaudeRPCConnection, CodexRPCConnection

TIMEOUT: float | None = None
MAX_OUTPUT = 2 * 1024 * 1024


class ProviderError(Exception):
    pass


class PermissionPromptError(ProviderError):
    pass


class QuotaExceeded(ProviderError):
    """The CLI explicitly rejected a call because its quota ran out."""


@dataclass(frozen=True)
class Provider:
    label: str
    command: tuple[str, ...] = ()
    protocol: str = "plain"
    model: str = ""
    usage_source: str = ""
    usage_command: tuple[str, ...] = ()
    resume_args: tuple[str, ...] = ()
    # Alternate initial args for providers that need extra disk persistence.
    disk_args: tuple[str, ...] = ()
    input_price: float | None = None
    output_price: float | None = None
    endpoint: str = ""
    api_key_env: str = ""
    key: str = ""
    models: tuple[str, ...] = ()
    models_dir: str = ""
    models_command: tuple[str, ...] = ()
    switch_command: tuple[str, ...] = ()
    rpc_protocol: str = ""
    rpc_command: tuple[str, ...] = ()
    interactive_command: tuple[str, ...] = ()

    @property
    def installed(self) -> bool:
        return bool(self.command or self.endpoint)

    def reusable(self, mode: str) -> bool:
        if mode == "off" or (self.disk_args and mode != "disk"):
            return False
        return self.protocol in ("acp", "codex-rpc", "claude-rpc", "openai") or bool(self.resume_args)


_CODEX = ("exec", "--json", "--color", "never", "--skip-git-repo-check", "--sandbox", "workspace-write")
_CLAUDE = ("--print", "--verbose", "--output-format", "stream-json")
BUILTINS = {
    "codex": Provider("Codex", ("codex", *_CODEX, "--ephemeral", "-"), "jsonl", usage_source="codex",
                      disk_args=(*_CODEX, "-"), resume_args=(*_CODEX, "resume", "{session}", "-"),
                      rpc_protocol="codex-rpc", rpc_command=("codex", "app-server", "--stdio"),
                      interactive_command=("codex",)),
    "claude": Provider("Claude", ("claude", *_CLAUDE), "jsonl", usage_source="claude",
                       resume_args=(*_CLAUDE, "--resume", "{session}"),
                       rpc_protocol="claude-rpc",
                       rpc_command=("claude", *_CLAUDE, "--input-format", "stream-json",
                                    "--permission-prompt-tool", "stdio"),
                       interactive_command=("claude",)),
    "agy": Provider("Agy", ("agy", "acp", "--sandbox", "--stdio"), "acp", usage_source="agy",
                    interactive_command=("agy",)),
}

_RPC_PROTOCOLS = ("acp", "codex-rpc", "claude-rpc")
_PROTOCOLS = ("plain", "jsonl", *_RPC_PROTOCOLS, "openai")


def interactive_argv(provider: Provider, cwd: Path, *, session_id: str = "", model: str = "") -> tuple[str, ...]:
    """Build a terminal invocation using the exact session handle, when available."""
    if provider.protocol == "openai":
        return ()
    command = provider.interactive_command or provider.command[:1]
    if not command:
        return ()
    source = provider.usage_source
    if source in ("codex", "claude") and len(command) == 1:
        if source == "codex":
            args = ("resume", session_id) if session_id else ("-C", str(cwd))
        else:
            args = ("--resume", session_id) if session_id else ()
        selected = model or provider.model
        return (*command, *args, *(("--model", selected) if selected else ()))
    return tuple(arg.replace("{cwd}", str(cwd)).replace("{session}", session_id) for arg in command)


@dataclass
class Session:
    """An RPC process, exact CLI session handle, or in-memory HTTP conversation."""

    connection: ACPConnection | CodexRPCConnection | ClaudeRPCConnection | None = None
    session_id: str = ""
    messages: list[dict[str, str]] = field(default_factory=list)

    @property
    def alive(self) -> bool:
        return self.connection.alive if self.connection else bool(self.session_id or self.messages)

    @property
    def active_session_id(self) -> str:
        return self.connection.session_id if self.connection else self.session_id

    async def close(self):
        if self.connection:
            await self.connection.close()
        self.connection = None
        self.session_id = ""
        self.messages.clear()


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


def _with_model(args: tuple[str, ...], model: str, *, before: tuple[str, ...] = ("resume", "--resume", "-")) -> tuple[str, ...]:
    if not args or not model:
        return args
    cleaned: list[str] = []
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in ("-m", "--model"):
            skip_next = True
            continue
        if arg.startswith("--model="):
            continue
        cleaned.append(arg)
    idx = next((i for i, a in enumerate(cleaned) if a in before), len(cleaned))
    cleaned[idx:idx] = ["--model", model]
    return tuple(cleaned)


def _parse_prices(entry: dict, key: str, defaults: tuple[float | None, float | None] = (None, None)) -> tuple[float | None, float | None]:
    result = []
    for rate_key, default in zip(("input_price", "output_price"), defaults):
        if rate_key not in entry:
            result.append(default)
            continue
        raw_rate = entry.get(rate_key)
        if raw_rate is None:
            result.append(None)
        elif (isinstance(raw_rate, bool) or not isinstance(raw_rate, (int, float))
              or not math.isfinite(raw_rate) or raw_rate < 0):
            raise ValueError(f"Expected non-negative number for {rate_key} in {key}")
        else:
            result.append(float(raw_rate))
    return result[0], result[1]


def _interactive_command(entry: dict, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    if "interactive_command" not in entry:
        return default
    argv = entry["interactive_command"]
    if not isinstance(argv, list) or not all(isinstance(arg, str) and arg for arg in argv):
        raise ValueError(f"Expected an interactive_command array for {key}")
    if not argv:
        return ()
    binary = shutil.which(os.path.expanduser(argv[0]))
    return (os.path.abspath(binary), *argv[1:]) if binary else ()


def discover(config: Path) -> dict[str, Provider]:
    settings = tomllib.loads(config.read_text()) if config.exists() else {}
    builtins = settings.get("builtins", True)
    if not isinstance(builtins, bool):
        raise ValueError("Expected builtins to be true or false")
    providers = {}
    for key, provider in (BUILTINS if builtins else {}).items():
        binary = executable(provider.command[0])
        command = (binary, *provider.command[1:]) if binary else ()
        rpc_command = (binary, *provider.rpc_command[1:]) if binary and provider.rpc_command else ()
        providers[key] = replace(provider, command=command, rpc_command=rpc_command,
                                 interactive_command=(binary,) if binary else ())

    if "providers" in settings:
        entries = settings["providers"]
        if not isinstance(entries, dict):
            raise ValueError("Expected [providers.name] sections in providers.toml")
        for key, entry in entries.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", key) or not isinstance(entry, dict):
                raise ValueError(f"Invalid provider section {key!r}")
            base = providers.get(key) if "command" not in entry else None
            default_protocol = base.protocol if base else "plain"
            if "endpoint" in entry and "command" not in entry:
                default_protocol = "openai"
            protocol = entry.get("protocol", default_protocol)
            if protocol not in _PROTOCOLS:
                raise ValueError(f"Expected protocol {', '.join(_PROTOCOLS)} for {key}")
            if base and protocol != "openai":
                label = entry.get("label", base.label)
                if not isinstance(label, str) or not label.strip():
                    raise ValueError(f"Expected a non-empty label for {key}")
                model = entry.get("model", base.model)
                if not isinstance(model, str):
                    raise ValueError(f"Expected a string model for {key}")
                model = model.strip()
                if "resume_args" in entry:
                    resume = entry.get("resume_args", [])
                    if (not isinstance(resume, list) or not all(isinstance(s, str) for s in resume)
                            or resume and (protocol != "jsonl" or resume.count("{session}") != 1)):
                        raise ValueError(f"Expected jsonl resume_args with one {{session}} argument for {key}")
                    resume_args = tuple(resume)
                else:
                    resume_args = base.resume_args
                if "usage_command" in entry:
                    usage = entry.get("usage_command", [])
                    if not isinstance(usage, list) or not all(isinstance(s, str) and s for s in usage):
                        raise ValueError(f"Expected a usage_command array for {key}")
                    if usage:
                        probe = shutil.which(os.path.expanduser(usage[0]))
                        usage_cmd = (os.path.abspath(probe), *usage[1:]) if probe else ()
                    else:
                        usage_cmd = ()
                else:
                    usage_cmd = base.usage_command
                in_price, out_price = _parse_prices(entry, key, (base.input_price, base.output_price))
                command = base.command
                disk_args = base.disk_args
                rpc_command = base.rpc_command
                if model and model != base.model and key in ("codex", "claude"):
                    if command:
                        command = (command[0], *_with_model(command[1:], model))
                    if disk_args:
                        disk_args = _with_model(disk_args, model)
                    if resume_args:
                        resume_args = _with_model(resume_args, model)
                    if key == "claude" and rpc_command:
                        rpc_command = (rpc_command[0], *_with_model(rpc_command[1:], model))
                if protocol == base.rpc_protocol:
                    command = rpc_command
                providers[key] = replace(
                    base, label=label.strip(), command=command, protocol=protocol,
                    model=model, usage_command=usage_cmd, resume_args=resume_args,
                    disk_args=disk_args, input_price=in_price, output_price=out_price,
                    rpc_command=rpc_command,
                    interactive_command=_interactive_command(entry, key, base.interactive_command),
                )
                continue
            if protocol == "openai":
                label = entry.get("label", key.capitalize())
                if not isinstance(label, str) or not label.strip():
                    raise ValueError(f"Expected a non-empty label for {key}")
                endpoint = validate_endpoint(entry.get("endpoint", ""))
                model = entry.get("model", "")
                if not isinstance(model, str):
                    raise ValueError(f"Expected a string model for {key}")
                api_key_env = entry.get("api_key_env", "")
                if not isinstance(api_key_env, str) or (api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", api_key_env)):
                    raise ValueError(f"Expected a valid environment variable name for api_key_env in {key}")
                usage = entry.get("usage_command", [])
                if not isinstance(usage, list) or not all(isinstance(s, str) and s for s in usage):
                    raise ValueError(f"Expected a usage_command array for {key}")
                if usage:
                    probe = shutil.which(os.path.expanduser(usage[0]))
                    usage = [os.path.abspath(probe), *usage[1:]] if probe else []
                raw_models = entry.get("models", [])
                if not isinstance(raw_models, list) or not all(isinstance(s, str) and s.strip() for s in raw_models):
                    raise ValueError(f"Expected a models string array for {key}")
                models = tuple(dict.fromkeys(s.strip() for s in raw_models))
                models_dir = entry.get("models_dir", "")
                if not isinstance(models_dir, str):
                    raise ValueError(f"Expected a string models_dir for {key}")
                models_cmd = entry.get("models_command", [])
                if not isinstance(models_cmd, list) or not all(isinstance(s, str) and s for s in models_cmd):
                    raise ValueError(f"Expected a models_command array for {key}")
                switch_cmd = entry.get("switch_command", [])
                if not isinstance(switch_cmd, list) or not all(isinstance(s, str) and s for s in switch_cmd):
                    raise ValueError(f"Expected a switch_command array for {key}")
                if switch_cmd and not any(("{model}" in arg or "{model_path}" in arg) for arg in switch_cmd):
                    raise ValueError(f"Expected {{model}} or {{model_path}} placeholder in switch_command for {key}")
                in_price, out_price = _parse_prices(entry, key, (0.0, 0.0))
                providers[key] = Provider(
                    label.strip(), (), "openai", model.strip(),
                    usage_command=tuple(usage), input_price=in_price, output_price=out_price,
                    endpoint=endpoint, api_key_env=api_key_env.strip(), key=key,
                    models=models, models_dir=models_dir.strip(),
                    models_command=tuple(models_cmd), switch_command=tuple(switch_cmd),
                )
                continue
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
            if protocol in _RPC_PROTOCOLS and any("{prompt}" in arg for arg in argv):
                raise ValueError(f"{protocol} uses stdio. Remove {{prompt}} from {key}")
            resume = entry.get("resume_args", [])
            if (not isinstance(resume, list) or not all(isinstance(s, str) for s in resume)
                    or resume and (protocol != "jsonl" or resume.count("{session}") != 1)):
                raise ValueError(f"Expected jsonl resume_args with one {{session}} argument for {key}")
            usage = entry.get("usage_command", [])
            if not isinstance(usage, list) or not all(isinstance(s, str) and s for s in usage):
                raise ValueError(f"Expected a usage_command array for {key}")
            if usage:
                probe = shutil.which(os.path.expanduser(usage[0]))
                usage = [os.path.abspath(probe), *usage[1:]] if probe else []
            in_price, out_price = _parse_prices(entry, key)
            binary = shutil.which(os.path.expanduser(argv[0]))
            providers[key] = Provider(label, (os.path.abspath(binary), *argv[1:]) if binary else (),
                                      protocol, model, usage_command=tuple(usage), resume_args=tuple(resume),
                                      input_price=in_price, output_price=out_price,
                                      interactive_command=_interactive_command(entry, key))
    if not providers:
        raise ValueError("Define at least one provider when builtins = false")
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


def _claude_permission_args(command: tuple[str, ...], permission_mode: str) -> tuple[str, ...]:
    if permission_mode not in ("workspace", "auto"):
        return command
    if any(arg == "--permission-mode" or arg.startswith("--permission-mode=")
           or arg == "--dangerously-skip-permissions" for arg in command):
        return command
    extra = ("--permission-mode", "acceptEdits") if permission_mode == "workspace" else ("--dangerously-skip-permissions",)
    return (command[0], *extra, *command[1:])


def _timeout_message(label: str, timeout: float | None) -> str:
    if timeout is None:
        return f"{label} timed out."
    if timeout >= 60:
        return f"{label} timed out after {int(timeout // 60)} minutes."
    return f"{label} timed out after {timeout:g}s."


async def run_cli(provider: Provider, prompt: str, cwd: Path, *,
                  activity: Callable[[str], None] = lambda _: None,
                  usage: Callable[[dict], None] = lambda _: None,
                  model: Callable[[str], None] = lambda _: None,
                  metrics: Callable[[dict], None] | None = None,
                  permit: PermissionHandler | None = None,
                  permission_mode: str = "ask",
                  isolated: bool = False, session: Session | None = None,
                  requested_model: str = "", tools: list[dict] | None = None) -> str:
    effective_timeout = TIMEOUT if (TIMEOUT is not None and TIMEOUT > 0) else None
    if provider.protocol == "openai":
        return await run_openai(
            provider, prompt, cwd,
            provider_key=provider.key,
            requested_model=requested_model,
            activity=activity, model=model, metrics=metrics,
            session=session, timeout=effective_timeout, max_output=MAX_OUTPUT,
            error_cls=ProviderError,
            tools=tools,
        )
    if not provider.command:
        raise ProviderError(f"{provider.label} is unavailable. Check your PATH or switch with Ctrl+P.")
    protocol = provider.protocol
    upgrade = (permit is not None and protocol not in _RPC_PROTOCOLS
               and provider.rpc_protocol in _RPC_PROTOCOLS and bool(provider.rpc_command))
    if upgrade:
        protocol = provider.rpc_protocol
    agy = provider.usage_source == "agy"

    def failure(message: str) -> ProviderError:
        hint = _agy_hint(message) if agy else ""
        detail = f"{provider.label} {message} {hint}".strip()
        if protocol not in _RPC_PROTOCOLS and needs_interactive_permission(message):
            return PermissionPromptError(detail)
        return ProviderError(detail)

    async def write_prompt() -> None:
        if use_stdin:
            try:
                # Keep the prompt out of argv and below Linux's per-argument size limit.
                proc.stdin.write(prompt.encode())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                proc.stdin.close()

    async def exchange(connection: ACPConnection | CodexRPCConnection | ClaudeRPCConnection) -> str:
        completed = False
        try:
            callbacks = {} if isinstance(connection, ACPConnection) else {"usage": usage}
            if isinstance(connection, CodexRPCConnection):
                connection.permission_mode = permission_mode
            async with asyncio.timeout(effective_timeout):
                reply = await connection.prompt(
                    prompt, cwd, label=provider.label, max_output=MAX_OUTPUT,
                    failure=failure, quota_exc=QuotaExceeded,
                    permission_exc=PermissionPromptError,
                    activity=activity, model=model, permit=permit, metrics=metrics, **callbacks,
                )
            completed = True
            return reply
        except TimeoutError as exc:
            raise ProviderError(_timeout_message(provider.label, effective_timeout)) from exc
        finally:
            if session is None or not completed:
                if session:
                    session.connection = None
                await connection.close(graceful=completed)

    env = dict(os.environ, PWD=str(cwd))
    if isolated:
        # A caller launched from a Git hook can still point Git at the parent
        # checkout despite the worker having its own current directory.
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX"):
            env.pop(key, None)

    async def spawn(argv: tuple[str, ...], use_stdin: bool = True) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, start_new_session=True, limit=MAX_OUTPUT,
                stdin=asyncio.subprocess.PIPE if use_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ProviderError(f"Could not start {provider.label}: {exc}") from exc

    if session and session.connection:
        return await exchange(session.connection)

    command = provider.rpc_command if upgrade else provider.command
    if protocol in _RPC_PROTOCOLS:
        session_id = session.session_id if session else ""
        selected_model = requested_model or provider.model
        if protocol == "claude-rpc":
            if selected_model:
                command = (command[0], *_with_model(command[1:], selected_model))
            if session_id:
                command = (*command, "--resume", session_id)
        proc = await spawn(command)
        if protocol == "codex-rpc":
            connection = CodexRPCConnection(proc, _stop, resume_thread_id=session_id,
                                            ephemeral=session is None, model=selected_model)
        elif protocol == "claude-rpc":
            connection = ClaudeRPCConnection(proc, _stop)
        else:
            connection = ACPConnection(proc, _stop)
        if session:
            session.connection = connection
        try:
            return await exchange(connection)
        except ProviderError:
            if (not upgrade or provider.protocol != "jsonl" or isinstance(connection, ACPConnection)
                    or not connection.unsupported_cli):
                raise
            protocol = provider.protocol
            command = provider.command

    if session and session.session_id:
        command = (command[0], *(session.session_id if arg == "{session}" else arg
                                for arg in provider.resume_args))
    elif session and provider.disk_args:
        command = (command[0], *provider.disk_args)
    if provider.usage_source == "claude":
        command = _claude_permission_args(command, permission_mode)
    argv = tuple(prompt if arg == "{prompt}" else arg for arg in command)
    use_stdin = "{prompt}" not in command
    proc = await spawn(argv, use_stdin)
    stream = Stream(activity, usage, model, metrics=metrics)

    async def output() -> str:
        if protocol == "plain":
            return await _read(proc.stdout)
        try:
            return await stream.read(proc.stdout)
        except (ValueError, TypeError, AttributeError) as exc:
            if quota_error(str(exc)):
                raise QuotaExceeded(f"{provider.label} usage limit reached.") from exc
            if isinstance(exc, json.JSONDecodeError) and needs_interactive_permission(exc.doc):
                raise PermissionPromptError(f"{provider.label} {exc.doc[:600]}".strip()) from exc
            raise failure(f"stream error: {exc}") from exc

    tasks = [asyncio.create_task(op) for op in (
        output(), _read(proc.stderr), write_prompt(), proc.wait()
    )]
    try:
        async with asyncio.timeout(effective_timeout):
            stdout, stderr, _, code = await asyncio.gather(*tasks)
    except BaseException as exc:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await _stop(proc)
        if isinstance(exc, TimeoutError):
            raise ProviderError(_timeout_message(provider.label, effective_timeout)) from exc
        raise

    if code != 0 or not stdout:
        reason = f"exited {code}" if code else "returned no text"
        noise = "\n".join(stream.non_json) if protocol != "plain" and stream.non_json else ""
        if quota_error(stderr) or quota_error(noise) or (code and quota_error(stdout)):
            raise QuotaExceeded(f"{provider.label} usage limit reached.")
        for message in (stderr, stdout, noise):
            if message and needs_interactive_permission(message):
                raise PermissionPromptError(f"{provider.label} {reason}. {message[-600:]}".strip())
        detail = (stderr or stdout or noise)[-600:]
        if agy and not detail:
            detail = "No final response. Check agy login and run wranglr --doctor agy."
        raise failure(f"{reason}. {detail}".strip())
    if session and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,255}", stream.session_id):
        session.session_id = stream.session_id
    return stdout
