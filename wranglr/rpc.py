"""Interactive stdio clients for Codex app-server and Claude stream-json."""

import asyncio
import json
import re
import shlex
from collections.abc import Callable
from pathlib import Path

from .acp import (
    PermissionHandler,
    PermissionRequest,
    _error_message,
    _first_str,
    _StdioConnection,
    needs_interactive_permission,
    normalize_permission_decision,
)
from .activity import Stream, parse_json_line, quota_error

_MAX_NON_JSON_RUN = 64
_MAX_NON_JSON_LINES = 24
_MAX_NON_JSON_BYTES = 4096

_CODEX_COMMAND = ("item/commandExecution/requestApproval", "execCommandApproval")
_CODEX_EDIT = ("item/fileChange/requestApproval", "applyPatchApproval")
_CODEX_PERMISSIONS = "item/permissions/requestApproval"
_APPROVAL_POLICIES = {"auto": "never", "workspace": "on-request", "ask": "untrusted"}
_CLAUDE_KINDS = {
    "bash": "execute", "shell": "execute",
    "edit": "edit", "write": "edit", "multiedit": "edit", "notebookedit": "edit",
    "read": "read", "glob": "read", "grep": "read", "ls": "read",
    "webfetch": "fetch", "websearch": "fetch",
}
_UNSUPPORTED_CLI = re.compile(
    r"\b(?:unknown|unrecognized|unsupported|unexpected|invalid|no such)\s+"
    r"(?:subcommand|command|option|flag)\b|flag provided but not defined|"
    r"(?:unexpected|unrecognized|invalid) (?:arguments?|choice)[^\n]*(?:app-server|--[\w-]+|stream-json)|"
    r"(?:app-server|--stdio|--input-format|--permission-prompt-tool)[^\n]*\bnot supported\b",
    re.IGNORECASE,
)


def _permission(title: str, kind: str, command: str, paths: list, detail: str) -> PermissionRequest:
    targets = tuple(dict.fromkeys(p for p in paths if isinstance(p, str) and p.strip()))
    lines = []
    if command:
        lines.append(f"Command: {command[:500]}")
    if targets:
        shown = ", ".join(targets[:4])
        if len(targets) > 4:
            shown += f" (+{len(targets) - 4} more)"
        lines.append(f"Path: {shown[:500]}")
    if detail:
        lines.append(detail[:600])
    return PermissionRequest(title, kind, "\n".join(lines), command=command, paths=targets)


def parse_codex_approval(method: str, params: dict) -> PermissionRequest | None:
    """Normalize both app-server approval formats for the workspace policy."""
    reason = _first_str(params.get("reason"), params.get("description"))
    if method in _CODEX_COMMAND:
        command = params.get("command")
        if isinstance(command, list):
            command = shlex.join(command)
        return _permission("Run command", "execute", _first_str(command, params.get("commandLine")),
                           [params.get("cwd")], reason)
    if method in _CODEX_EDIT:
        changes = params.get("fileChanges") or params.get("changes") or []
        paths = [params.get("path"), params.get("grantRoot")]
        if isinstance(params.get("paths"), list):
            paths.extend(params["paths"])
        if isinstance(changes, dict):
            paths.extend(changes)
        elif isinstance(changes, list):
            paths.extend(c.get("path") if isinstance(c, dict) else c for c in changes)
        return _permission("Edit files", "edit", "", paths, reason)
    if method == _CODEX_PERMISSIONS:
        permissions = params.get("permissions") or {}
        fs = permissions.get("fileSystem") or {}
        paths = [params.get("cwd")]
        for key in ("read", "write"):
            if isinstance(fs.get(key), list):
                paths.extend(fs[key])
        detail = "\n".join(filter(None, (reason, json.dumps(permissions, ensure_ascii=False))))
        return _permission("Additional permissions", "permission", "", paths, detail)
    return None


def parse_claude_permission(request: dict) -> PermissionRequest:
    tool = _first_str(request.get("tool_name"), "Tool permission")
    inputs = request.get("input") or {}
    kind = _CLAUDE_KINDS.get(tool.lower(), "other")
    command = _first_str(inputs.get("command"), inputs.get("cmd"))
    paths = [inputs.get(key) for key in ("file_path", "path", "notebook_path", "directory", "cwd")]
    paths.append(request.get("blocked_path"))
    if isinstance(inputs.get("file_paths"), list):
        paths.extend(inputs["file_paths"])
    detail = _first_str(request.get("description"), inputs.get("description"),
                        inputs.get("url"), inputs.get("query"), inputs.get("pattern"))
    if not detail and not command and not any(paths) and inputs:
        detail = json.dumps(inputs, ensure_ascii=False)
    return _permission(tool, kind, command, paths, detail)


async def _decide(permit: PermissionHandler | None, request: PermissionRequest) -> tuple[bool, bool]:
    return normalize_permission_decision(await permit(request) if permit else None)


class _RPCConnection(_StdioConnection):
    """Common per-prompt stream, error handling and early CLI-exit detection."""

    _session_id = ""
    saw_output = False
    unsupported_cli = False

    def __init__(self, proc, stop):
        super().__init__(proc, stop)
        self._non_json: list[str] = []
        self._non_json_bytes = 0
        self._non_json_run = 0

    @property
    def session_id(self) -> str:
        return self._session_id

    def _record_non_json(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or len(self._non_json) >= _MAX_NON_JSON_LINES:
            return
        remaining = _MAX_NON_JSON_BYTES - self._non_json_bytes
        if remaining <= 0:
            return
        snippet = cleaned[:remaining]
        self._non_json.append(snippet)
        self._non_json_bytes += len(snippet)

    async def _receive(self) -> dict:
        while True:
            try:
                line = await self.proc.stdout.readline()
            except ValueError as exc:
                raise ValueError("CLI output exceeded 2 MiB. Try a smaller task.") from exc
            if not line:
                raise EOFError
            event, ok, text = parse_json_line(line)
            if not text:
                continue
            if not ok:
                if not self.saw_output and _UNSUPPORTED_CLI.search(text):
                    raise EOFError(text)
                self._record_non_json(text)
                self._non_json_run += 1
                if self._non_json_run > _MAX_NON_JSON_RUN:
                    raise EOFError("\n".join(self._non_json[-10:]))
                continue
            self._non_json_run = 0
            if isinstance(event, dict):
                return event

    async def prompt(self, prompt: str, cwd: Path, *, label: str, max_output: int,
                     failure: Callable[[str], Exception], quota_exc: type[Exception],
                     activity: Callable[[str], None], model: Callable[[str], None],
                     permit: PermissionHandler | None, metrics: Callable[[dict], None] | None = None,
                     usage: Callable[[dict], None] = lambda _: None,
                     permission_exc: type[Exception] | None = None) -> str:
        stream = Stream(activity, usage, model, metrics=metrics)
        self._non_json.clear()
        self._non_json_bytes = 0
        self._non_json_run = 0
        try:
            if self.seen_model:
                stream.process({"type": "system", "model": self.seen_model})
            await self._run(prompt, cwd, stream, permit, max_output)
            reply = stream.text.strip()
            if stream.limited or quota_error(stream.error):
                raise quota_exc(f"{label} usage limit reached.")
            if stream.error:
                raise failure(stream.error[:600])
            if not reply:
                raise failure("returned no text. No final response.")
            if len(stream.text.encode()) > max_output:
                raise failure("CLI output exceeded 2 MiB. Try a smaller task.")
            return reply
        except (EOFError, BrokenPipeError, ConnectionResetError) as exc:
            # A rejected flag can close stdin before the first write finishes.
            self.proc.stdin.close()
            remaining = await self.proc.stdout.read()
            code = await self.proc.wait()
            stderr = await asyncio.shield(self.stderr_task)
            noise = "\n".join(self._non_json)
            detail = "\n".join(filter(None, (str(exc), noise, remaining.decode(errors="replace"), stderr)))
            if quota_error(detail):
                raise quota_exc(f"{label} usage limit reached.") from exc
            self.unsupported_cli = bool(code > 0 and not self.saw_output and _UNSUPPORTED_CLI.search(detail))
            reason = f"exited {code}" if code else "closed RPC connection"
            if permission_exc is not None and not self.unsupported_cli and needs_interactive_permission(detail):
                raise permission_exc(f"{label} {reason}. {detail[-600:]}".strip()) from exc
            raise failure(f"{reason}. {detail[-600:] or 'No final response.'}") from exc
        except (ValueError, TypeError, AttributeError) as exc:
            raise failure(f"RPC stream error: {exc}") from exc
        finally:
            self.seen_model = stream.model
            if not self.unsupported_cli:
                stream.emit_metrics()


class CodexRPCConnection(_RPCConnection):
    """One app-server thread with a fresh turn and callbacks for each prompt."""

    def __init__(self, proc, stop, *, resume_thread_id: str = "", ephemeral: bool = True,
                 permission_mode: str = "ask", model: str = ""):
        super().__init__(proc, stop)
        self.resume_thread_id = resume_thread_id
        self.ephemeral = ephemeral
        self.permission_mode = permission_mode
        self.model = model
        self.next_id = 0

    async def _request(self, method: str, params: dict) -> int:
        self.next_id += 1
        await self._send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        return self.next_id

    async def _approval(self, msg: dict, permit: PermissionHandler | None) -> None:
        method = msg["method"]
        params = msg.get("params") or {}
        request = parse_codex_approval(method, params)
        response = {"jsonrpc": "2.0", "id": msg["id"]}
        if request is None:
            response["error"] = {"code": -32601, "message": f"Unsupported client method: {method}"}
        else:
            same_thread = params.get("threadId", self.session_id) == self.session_id
            allowed, always = await _decide(permit if same_thread else None, request)
            if method == _CODEX_PERMISSIONS:
                result = {"permissions": (params.get("permissions") or {}) if allowed else {},
                          "scope": "session" if allowed and always else "turn"}
            elif method in (_CODEX_COMMAND[1], _CODEX_EDIT[1]):
                decision = "approved_for_session" if always else "approved"
                result = {"decision": decision if allowed else {"denied": {"rejection": "Declined in Wranglr"}}}
            else:
                decision = "acceptForSession" if always else "accept"
                result = {"decision": decision if allowed else "decline"}
            response["result"] = result
        await self._send(response)

    async def _message(self, req_id: int, stream: Stream, permit: PermissionHandler | None) -> dict:
        """Dispatch server requests before matching responses, even when IDs collide."""
        while True:
            msg = await self._receive()
            if "method" not in msg:
                if msg.get("id") != req_id:
                    continue
                if msg.get("error"):
                    stream.error = _error_message(msg["error"])
                return msg
            method = msg["method"]
            raw_params = msg.get("params")
            data = raw_params if isinstance(raw_params, dict) else {}
            if "id" in msg:
                self.saw_output = True
                await self._approval(msg, permit)
            elif method == "account/rateLimits/updated":
                stream.usage(data)
            elif self.session_id and data.get("threadId", self.session_id) != self.session_id:
                continue
            elif method == "error":
                if not data.get("willRetry"):
                    stream.error = _error_message(data.get("error") or data)
                    return msg
            elif self.session_id:
                return msg

    async def _run(self, prompt: str, cwd: Path, stream: Stream, permit: PermissionHandler | None,
                   max_output: int) -> None:
        params = {"cwd": str(cwd), "approvalPolicy": _APPROVAL_POLICIES.get(self.permission_mode, "untrusted")}
        if self.model:
            params["model"] = self.model
        if not self.session_id:
            init = await self._request("initialize", {
                "clientInfo": {"name": "wranglr", "title": "Wranglr", "version": "0.1.0"},
            })
            await self._message(init, stream, permit)
            if stream.error:
                return
            await self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            thread_params = dict(params, sandbox="workspace-write")
            if self.resume_thread_id:
                method = "thread/resume"
                thread_params["threadId"] = self.resume_thread_id
            else:
                method = "thread/start"
                thread_params["ephemeral"] = self.ephemeral
            req_id = await self._request(method, thread_params)
            msg = await self._message(req_id, stream, permit)
            if stream.error:
                return
            result = msg.get("result") or {}
            thread = result.get("thread") or {}
            self._session_id = _first_str(thread.get("id"), result.get("threadId"))
            if not self.session_id:
                stream.error = f"Codex {method} returned no thread ID."
                return
            stream.process({"type": "thread.started", "thread": thread, "model": result.get("model")})

        params.update(threadId=self.session_id, input=[{"type": "text", "text": prompt}])
        req_id = await self._request("turn/start", params)
        turn_id = ""
        chunks = []
        output_size = 0
        while True:
            msg = await self._message(req_id, stream, permit)
            if stream.error:
                return
            if "method" not in msg:
                result = msg.get("result") or {}
                turn = result.get("turn") or {}
                turn_id = _first_str(turn.get("id"), result.get("turnId"))
                stream.process({"type": "turn.started", "turn": turn, "model": result.get("model")})
                continue
            method = msg["method"]
            raw_params = msg.get("params")
            data = raw_params if isinstance(raw_params, dict) else {}
            if turn_id and data.get("turnId", turn_id) != turn_id:
                continue
            if method.startswith(("item/", "turn/")) or method == "thread/tokenUsage/updated":
                self.saw_output = True
            if method == "item/agentMessage/delta":
                delta = data.get("delta")
                if isinstance(delta, str) and delta:
                    output_size += len(delta.encode())
                    chunks.append(delta)
                    stream.process({"type": "content_block_start", "content_block": {"type": "text"}})
            elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                stream.process({"type": "content_block_start", "content_block": {"type": "thinking"}})
            elif method in ("item/started", "item/completed"):
                raw_item = data.get("item")
                item = dict(raw_item) if isinstance(raw_item, dict) else {}
                action = item.get("type", "")
                if not isinstance(action, str):
                    action = ""
                item["type"] = re.sub(r"(?<!^)(?=[A-Z])", "_", action).lower()
                if "exitCode" in item:
                    item["exit_code"] = item["exitCode"]
                if item["type"] == "agent_message" and method == "item/completed":
                    raw_text = item.get("text")
                    item["text"] = raw_text if isinstance(raw_text, str) and raw_text else "".join(chunks)
                    if not chunks:
                        output_size += len(item["text"].encode())
                    chunks.clear()
                stream.process({"type": method.replace("/", "."), "item": item})
            elif method == "thread/tokenUsage/updated":
                stream.process(msg)
            elif method == "turn/completed":
                turn = data.get("turn") or data
                status = turn.get("status", "completed")
                if status != "completed" or turn.get("error"):
                    stream.error = _error_message(turn.get("error") or f"Codex turn {status}.")
                elif chunks:
                    stream.text = "".join(chunks)
                return
            if output_size > max_output:
                stream.error = "CLI output exceeded 2 MiB. Try a smaller task."
                return


class ClaudeRPCConnection(_RPCConnection):
    """Claude print mode with a persistent stream and in-band tool permissions."""

    async def _control(self, event: dict, permit: PermissionHandler | None) -> None:
        request = event.get("request") or {}
        response = {"request_id": event.get("request_id")}
        if request.get("subtype") != "can_use_tool":
            response.update(subtype="error", error=f"Unsupported control request: {request.get('subtype')}")
        else:
            allowed, always = await _decide(permit, parse_claude_permission(request))
            if allowed:
                result = {"behavior": "allow", "updatedInput": request.get("input") or {}}
                if always and request.get("permission_suggestions"):
                    result["updatedPermissions"] = request["permission_suggestions"]
            else:
                result = {"behavior": "deny", "message": "Declined in Wranglr"}
            response.update(subtype="success", response=result)
        await self._send({"type": "control_response", "response": response})

    async def _run(self, prompt: str, cwd: Path, stream: Stream, permit: PermissionHandler | None,
                   max_output: int) -> None:
        await self._send({"type": "user", "message": {"role": "user", "content": prompt}})
        while True:
            event = await self._receive()
            kind = event.get("type")
            if kind in ("control_request", "assistant", "result", "user", "stream_event"):
                self.saw_output = True
            if kind == "control_request":
                await self._control(event, permit)
                continue
            stream.process(event)
            self._session_id = stream.session_id or self.session_id
            if kind == "result":
                if str(event.get("subtype", "")).startswith("error") and not stream.error:
                    stream.error = str(event.get("result") or event.get("errors") or event["subtype"])
                return
            if len(stream.text.encode()) > max_output:
                stream.error = "CLI output exceeded 2 MiB. Try a smaller task."
                return
