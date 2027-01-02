"""Agent Client Protocol (ACP) stdio JSON-RPC 2.0 client for providers like Agy."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .activity import parse_json_line, quota_error, tool_label

_MAX_NON_JSON_RUN = 64
_MAX_NON_JSON_LINES = 24
_MAX_NON_JSON_BYTES = 4096
from .economics import CallMetrics

MAX_STDERR = 64 * 1024
SHUTDOWN_GRACE = 1.0


@dataclass(frozen=True)
class PermissionRequest:
    title: str
    kind: str = ""
    detail: str = ""
    options: tuple[dict, ...] = ()
    command: str = ""
    paths: tuple[str, ...] = ()
    can_suspend: bool = False


PermissionDecision = bool | str
PermissionHandler = Callable[[PermissionRequest], Awaitable[PermissionDecision]]

_INTERACTIVE_PERMISSION_RE = re.compile(
    r"\b(?:waiting for (?:user )?(?:input|approval|confirmation)|open agy in this project|"
    r"approval (?:is )?required|requires? (?:user |interactive )?(?:approval|confirmation)|"
    r"permission (?:is )?required|tool permissions?|interactive approval|"
    r"cannot prompt\b[^\n]*\bnon[- ]interactive|"
    r"""trust\b[^\n.!?]*\bdirectory|press ['"]?y['"]? to|approve this)\b""",
    re.IGNORECASE,
)
_OS_PERMISSION_RE = re.compile(
    r"\b(?:read|write|execute|file|root|admin|administrator|access|filesystem) permission (?:is )?required\b|"
    r"\btrust (?:store|anchor|certificate) directory\b", re.IGNORECASE,
)


def needs_interactive_permission(message: str) -> bool:
    """Recognize CLI prompts that need a user response in a terminal."""
    return bool(_INTERACTIVE_PERMISSION_RE.search(_OS_PERMISSION_RE.sub("", message or "")))


_SENSITIVE_PATH_RE = re.compile(
    r"(?:^|[\\/])(?:\.ssh|\.aws|\.gnupg|\.netrc|\.kube|\.docker|\.config[\\/]gh|"
    r"\.gemini[\\/]antigravity-cli[\\/]settings\.json)(?:$|[\\/])",
    re.I,
)
_DANGEROUS_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*|\$\(|`)(?:"
    r"sudo|doas|pkexec|su\b|systemctl|service\b|shutdown|reboot|poweroff|halt\b|"
    r"mount\b|umount\b|mkfs\S*|fdisk\b|parted\b|dd\b|passwd\b|useradd\b|usermod\b|visudo\b|"
    r"ssh\b|scp\b|sftp\b|rsync\b|"
    r"git\s+(?:push|rebase)\b|"
    r"git\s+reset\s+--hard\b|"
    r"git\s+clean\s+[^\n;|&]*-[a-zA-Z]*f|"
    r"git\s+branch\s+-D\b|"
    r"git\s+checkout\s+--\s+\.|"
    r"gh\s+(?:pr|issue|release|repo|auth|api)\b|"
    r"(?:npm|pnpm|yarn|cargo|gem|poetry)\s+publish\b|"
    r"twine\s+upload\b|"
    r"chmod\s+[^\n;|&]*-R\s+777\b|"
    r"chown\s+[^\n;|&]*-R\b|"
    r"rm\s+[^\n;|&]*-[a-zA-Z]*r[a-zA-Z]*f[^\n;|&]*(?:\s+(?:/|~|\$HOME|\.\.|/\*))|"
    r"rm\s+[^\n;|&]*-[a-zA-Z]*f[a-zA-Z]*r[^\n;|&]*(?:\s+(?:/|~|\$HOME|\.\.|/\*))"
    r")|"
    r"(?:curl|wget)\b[^\n]*\|\s*(?:ba|z|da|k)?sh\b|"
    r"(?:curl|wget)\b[^\n]*\|\s*python[23]?\b|"
    r"(?:^|\s)(?:/etc/|/usr/|/boot/|/sys/|/proc/|~/\.ssh|~/\.aws|~/\.gnupg)",
    re.I,
)


def _first_str(*values) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _model_from_options(options, current_value: str) -> str:
    if not current_value:
        return ""
    if isinstance(options, list):
        for option in options:
            if not isinstance(option, dict):
                continue
            value = _first_str(option.get("value"), option.get("modelId"), option.get("id"))
            if value == current_value:
                name = _first_str(option.get("name"))
                # Prefer display name when currentValue is an internal enum identifier.
                if name and re.fullmatch(r"[A-Z0-9_]{4,}", current_value):
                    return name
                break
    return current_value


def extract_acp_model(payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    config_options = payload.get("configOptions")
    if isinstance(config_options, list):
        for item in config_options:
            if not isinstance(item, dict):
                continue
            if item.get("category") == "model" or item.get("id") == "model":
                current = _first_str(item.get("currentValue"), item.get("value"))
                resolved = _model_from_options(item.get("options"), current)
                if resolved:
                    return resolved
    models = payload.get("models")
    if isinstance(models, dict):
        current = _first_str(models.get("currentModelId"), models.get("model"))
        resolved = _model_from_options(models.get("availableModels"), current)
        if resolved:
            return resolved
    meta = payload.get("_meta")
    if isinstance(meta, dict):
        ag = meta.get("antigravity") if isinstance(meta.get("antigravity"), dict) else {}
        name = _first_str(meta.get("model"), ag.get("model"), ag.get("modelName"))
        if name:
            return name
    return _first_str(payload.get("model"), payload.get("modelName"), payload.get("model_name"))


def _safe_tool_inputs(tool_call: dict) -> dict:
    inputs: dict[str, str] = {}
    raw = tool_call.get("rawInput")
    if isinstance(raw, dict):
        for key in ("file_path", "path", "Path", "TargetFile", "DirectoryPath"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                inputs["path"] = val.strip()
                break
        for key in ("command", "CommandLine", "cmd"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                inputs["command"] = val.strip()
                break
    if "path" not in inputs:
        locations = tool_call.get("locations")
        if isinstance(locations, list):
            for loc in locations:
                if isinstance(loc, dict) and isinstance(loc.get("path"), str) and loc["path"].strip():
                    inputs["path"] = loc["path"].strip()
                    break
    return inputs


def _activity_label(tool_call: dict, previous: str = "") -> str:
    kind = _first_str(tool_call.get("kind")).lower()
    inputs = _safe_tool_inputs(tool_call)
    if kind and kind != "other":
        name = "run" if kind == "execute" else kind
        return tool_label(name, inputs)
    title = _first_str(tool_call.get("title"))
    if title and re.fullmatch(r"[a-zA-Z0-9_./ -]{1,32}", title):
        return tool_label(title, inputs)
    if previous:
        return previous
    return tool_label("tool", inputs)


def _content_text(content) -> str:
    if isinstance(content, dict):
        if content.get("type") == "text" and isinstance(content.get("text"), str):
            return content["text"]
        inner = content.get("content")
        if isinstance(inner, dict) and inner.get("type") == "text" and isinstance(inner.get("text"), str):
            return inner["text"]
        return ""
    if isinstance(content, list):
        return "".join(_content_text(block) for block in content)
    return ""


def parse_permission_request(params: dict) -> PermissionRequest:
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    title = _first_str(tool_call.get("title"), tool_call.get("name"), tool_call.get("kind"), "Tool permission")
    kind = _first_str(tool_call.get("kind"))
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}

    details: list[str] = []
    command = ""
    for key in ("CommandLine", "command", "cmd", "script"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            command = val.strip()
            details.append(f"Command: {command[:500]}")
            break

    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict):
                val = _first_str(loc.get("path"))
                if val and val not in paths:
                    paths.append(val)
    for key in ("file_path", "path", "Path", "TargetFile", "DirectoryPath", "cwd"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip() and val.strip() not in paths:
            paths.append(val.strip())
    if paths:
        shown = ", ".join(paths[:4])
        if len(paths) > 4:
            shown += f" (+{len(paths) - 4} more)"
        details.append(f"Path: {shown[:500]}")

    text = _content_text(tool_call.get("content")).strip()
    if text:
        details.append(text[:600])

    if not details and raw:
        details.append(json.dumps(raw, ensure_ascii=False)[:400])

    options = tuple(opt for opt in (params.get("options") or ()) if isinstance(opt, dict))
    return PermissionRequest(
        title=title,
        kind=kind,
        detail="\n".join(details),
        options=options,
        command=command,
        paths=tuple(paths),
    )


def normalize_permission_decision(decision: PermissionDecision | None) -> tuple[bool, bool]:
    """Return (allowed, always) from bool or 'once'|'always'|'deny'."""
    if isinstance(decision, str):
        value = decision.strip().lower()
        if value in ("always", "allow_always"):
            return True, True
        if value in ("once", "yes", "allow", "allow_once", "true"):
            return True, False
        return False, False
    return bool(decision), False


def _path_in_workspace(raw_path: str, cwd: Path) -> bool:
    try:
        root = cwd.expanduser().resolve()
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        return resolved.is_relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def is_safe_workspace_command(command: str) -> bool:
    cleaned = " ".join((command or "").split())
    if not cleaned:
        return False
    if _SENSITIVE_PATH_RE.search(cleaned):
        return False
    return _DANGEROUS_CMD_RE.search(cleaned) is None


def auto_allow_reason(request: PermissionRequest, mode: str, cwd: Path) -> tuple[bool, bool, str]:
    """Evaluate project tool-permission policy. Returns (allowed, use_always, reason)."""
    policy = (mode or "ask").strip().lower()
    if policy == "auto":
        return True, True, "auto"
    if policy != "workspace":
        return False, False, ""

    kind = (request.kind or "").strip().lower()
    if any(_SENSITIVE_PATH_RE.search(p) for p in request.paths):
        return False, False, ""

    if kind in ("read", "search", "fetch", "think"):
        return True, False, f"workspace {kind}"

    if kind in ("edit", "write", "move", "delete", "create"):
        if request.paths and all(_path_in_workspace(p, cwd) for p in request.paths):
            return True, False, f"workspace {kind}"
        return False, False, ""

    if kind == "execute" or request.command:
        if request.command and is_safe_workspace_command(request.command):
            if not request.paths or all(_path_in_workspace(p, cwd) for p in request.paths):
                return True, False, "workspace command"
        return False, False, ""

    if request.paths and all(_path_in_workspace(p, cwd) for p in request.paths):
        title_low = (request.title or "").lower()
        if any(word in title_low for word in ("read", "search", "list", "grep", "find", "edit", "write")):
            return True, False, "workspace tool"
    return False, False, ""


def choose_permission_outcome(options: tuple[dict, ...], allowed: bool, *, always: bool = False) -> dict:
    # Single-action approvals never silently grant a sticky permission.
    if allowed:
        preferred = ("allow_always", "allow_once") if always else ("allow_once",)
        for want in preferred:
            for opt in options:
                oid = _first_str(opt.get("optionId"), opt.get("id"))
                if oid and _first_str(opt.get("kind"), oid).lower() == want:
                    return {"outcome": {"outcome": "selected", "optionId": oid}}
        return {"outcome": {"outcome": "cancelled"}}
    for opt in options:
        oid = _first_str(opt.get("optionId"), opt.get("id"))
        if oid and _first_str(opt.get("kind"), oid).lower() == "reject_once":
            return {"outcome": {"outcome": "selected", "optionId": oid}}
    return {"outcome": {"outcome": "cancelled"}}


async def _read_stderr_tail(stream: asyncio.StreamReader) -> str:
    data = bytearray()
    while chunk := await stream.read(65536):
        data += chunk
        if len(data) > MAX_STDERR:
            del data[:-MAX_STDERR]
    return data.decode(errors="replace").strip()


def _error_message(error) -> str:
    if isinstance(error, dict):
        message = _first_str(error.get("message"))
        data = error.get("data")
        if isinstance(data, str) and data.strip() and data.strip() not in message:
            message = f"{message}: {data.strip()}" if message else data.strip()
        elif isinstance(data, dict):
            detail = _first_str(data.get("message"), data.get("details"), data.get("error"))
            if detail and detail not in message:
                message = f"{message}: {detail}" if message else detail
        return message or "ACP request failed"
    return str(error or "ACP request failed")


class _StdioConnection:
    """Own the subprocess and its stderr reader for the lifetime of a session."""

    def __init__(self, proc: asyncio.subprocess.Process,
                 stop: Callable[[asyncio.subprocess.Process], Awaitable[None]]):
        self.proc = proc
        self.stop = stop
        self.stderr_task = asyncio.create_task(_read_stderr_tail(proc.stderr))
        self.seen_model = ""

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None and not self.proc.stdout.at_eof() and not self.proc.stdin.is_closing()

    async def close(self, graceful: bool = True) -> None:
        proc = self.proc
        proc.stdin.close()
        try:
            if graceful:
                async with asyncio.timeout(SHUTDOWN_GRACE):
                    await proc.stdout.read()
                    await proc.wait()
                    await asyncio.shield(self.stderr_task)
                return
        except TimeoutError:
            pass
        finally:
            # Release the stderr reader before stop() drains both pipes.
            if not self.stderr_task.done():
                self.stderr_task.cancel()
            await asyncio.gather(self.stderr_task, return_exceptions=True)
            if proc.returncode is None:
                await self.stop(proc)

    async def _send(self, payload: dict) -> None:
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        self.proc.stdin.write(data)
        await self.proc.stdin.drain()


class ACPConnection(_StdioConnection):
    """One private stdio connection, with a fresh set of callbacks per prompt."""

    def __init__(self, proc: asyncio.subprocess.Process,
                 stop: Callable[[asyncio.subprocess.Process], Awaitable[None]]):
        super().__init__(proc, stop)
        self.session_id = ""
        self.next_id = 0

    async def prompt(self, prompt: str, cwd: Path, *, label: str, max_output: int,
                     failure: Callable[[str], Exception], quota_exc: type[Exception],
                     activity: Callable[[str], None], model: Callable[[str], None],
                     permit: PermissionHandler | None,
                     metrics: Callable[[dict], None] | None = None,
                     permission_exc: type[Exception] | None = None) -> str:
        proc = self.proc
        chunks: list[str] = []
        output_size = 0
        tool_labels: dict[str, str] = {}
        tool_marks: dict[str, str] = {}
        phase = ""
        call_metrics = CallMetrics()

        def set_phase(next_phase: str, text_label: str) -> None:
            nonlocal phase
            if phase != next_phase:
                phase = next_phase
                activity(text_label)

        def report_model(payload) -> None:
            name = extract_acp_model(payload)
            if name and name != self.seen_model:
                self.seen_model = name
                model(name)

        async def send(payload: dict) -> None:
            try:
                await self._send(payload)
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise failure("closed ACP stdin unexpectedly.") from exc

        def handle_update(params: dict) -> None:
            nonlocal output_size, phase
            update = params.get("update") if isinstance(params.get("update"), dict) else {}
            report_model(params)
            report_model(update)
            kind = update.get("sessionUpdate")
            if kind == "agent_thought_chunk":
                set_phase("thinking", "… Thinking")
            elif kind == "agent_message_chunk":
                text = _content_text(update.get("content"))
                if text:
                    output_size += len(text.encode())
                    if output_size > max_output:
                        raise failure("CLI output exceeded 2 MiB. Try a smaller task.")
                    chunks.append(text)
                    set_phase("drafting", "✎ Drafting response")
            elif kind in ("tool_call", "tool_call_update"):
                tool_id = _first_str(update.get("toolCallId"))
                previous_label = tool_labels.get(tool_id, "")
                label_text = _activity_label(update, previous_label)
                if tool_id:
                    tool_labels[tool_id] = label_text
                status = _first_str(update.get("status")).lower()
                if status in ("completed", "done"):
                    mark = "✓ "
                elif status in ("failed", "error", "cancelled", "rejected"):
                    mark = "× "
                elif status in ("pending", "in_progress", "running") or kind == "tool_call":
                    mark = "› "
                else:
                    return
                if tool_id and tool_marks.get(tool_id) == mark and label_text == previous_label:
                    return
                phase = ""
                if tool_id:
                    tool_marks[tool_id] = mark
                activity(mark + label_text)

        async def handle_request(msg: dict) -> None:
            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "session/request_permission":
                request = parse_permission_request(params)
                same_session = params.get("sessionId", self.session_id) == self.session_id
                can_permit = (
                    choose_permission_outcome(request.options, True, always=True)["outcome"]["outcome"] == "selected"
                )
                if same_session and self.session_id and permit and can_permit:
                    decision = await permit(request)
                    allowed, always = normalize_permission_decision(decision)
                    if allowed:
                        outcome = choose_permission_outcome(request.options, True, always=always)
                        if outcome["outcome"]["outcome"] != "selected":
                            outcome = choose_permission_outcome(request.options, False)
                    else:
                        outcome = choose_permission_outcome(request.options, False)
                else:
                    outcome = choose_permission_outcome(request.options, False)
                await send({"jsonrpc": "2.0", "id": req_id, "result": outcome})
            else:
                await send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
                })

        async def call(method: str, params: dict) -> dict:
            self.next_id += 1
            req_id = self.next_id
            await send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            non_json: list[str] = []
            non_json_bytes = 0
            non_json_run = 0
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError as exc:
                    raise failure("ACP event exceeded 2 MiB.") from exc
                if not line:
                    code = await proc.wait()
                    stderr = await asyncio.shield(self.stderr_task)
                    detail = "\n".join(filter(None, ("\n".join(non_json), stderr)))
                    if quota_error(detail):
                        raise quota_exc(f"{label} usage limit reached.")
                    reason = f"exited {code}" if code else "closed ACP connection"
                    if permission_exc is not None and needs_interactive_permission(detail):
                        raise permission_exc(f"{label} {reason}. {detail[-600:]}".strip())
                    raise failure(f"{reason}. {detail[-600:] or 'No final response.'}".strip())
                msg, ok, text = parse_json_line(line)
                if not text:
                    continue
                if not ok:
                    if len(non_json) < _MAX_NON_JSON_LINES and non_json_bytes < _MAX_NON_JSON_BYTES:
                        snippet = text[: _MAX_NON_JSON_BYTES - non_json_bytes]
                        non_json.append(snippet)
                        non_json_bytes += len(snippet)
                    non_json_run += 1
                    if non_json_run > _MAX_NON_JSON_RUN:
                        sample = "\n".join(non_json[-10:])
                        if quota_error(sample):
                            raise quota_exc(f"{label} usage limit reached.")
                        if permission_exc is not None and needs_interactive_permission(sample):
                            raise permission_exc(f"{label} {sample[-600:]}".strip())
                        raise failure(f"ACP non-JSON output: {sample[-400:]}")
                    continue
                non_json_run = 0
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:
                    if "id" in msg:
                        await handle_request(msg)
                    elif msg.get("method") == "session/update":
                        params_obj = msg.get("params")
                        if (isinstance(params_obj, dict)
                                and params_obj.get("sessionId", self.session_id) == self.session_id):
                            call_metrics.add_event(msg)
                            handle_update(params_obj)
                    continue
                if msg.get("id") == req_id:
                    if "error" in msg and msg["error"] is not None:
                        message = _error_message(msg["error"])
                        if quota_error(message):
                            raise quota_exc(f"{label} usage limit reached.")
                        raise failure(message[:600])
                    result = msg.get("result")
                    if method == "session/prompt":
                        call_metrics.add_event(msg)
                    return result if isinstance(result, dict) else {}

        try:
            if not self.session_id:
                await call("initialize", {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "wranglr", "version": "0.1"},
                })
                session = await call("session/new", {"cwd": str(cwd), "mcpServers": []})
                report_model(session)
                self.session_id = _first_str(session.get("sessionId"))
                if not self.session_id:
                    raise failure("ACP session/new returned no sessionId.")
            elif self.seen_model:
                model(self.seen_model)
            result = await call("session/prompt", {
                "sessionId": self.session_id,
                "prompt": [{"type": "text", "text": prompt}],
            })
            report_model(result)
            stop_reason = _first_str(result.get("stopReason")).lower()
            reply = "".join(chunks).strip()
            if stop_reason and stop_reason != "end_turn":
                raise failure(f"stopped ({stop_reason}).")
            if not reply:
                await self.close()
                stderr = "" if self.stderr_task.cancelled() else self.stderr_task.result()
                if quota_error(stderr):
                    raise quota_exc(f"{label} usage limit reached.")
                raise failure(f"returned no text. {stderr[-600:] or 'No final response.'}")
            return reply
        finally:
            call_metrics.emit(metrics)
