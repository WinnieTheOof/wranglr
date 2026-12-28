"""Agent Client Protocol (ACP) stdio JSON-RPC 2.0 client for providers like Agy."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .activity import quota_error, tool_label

MAX_STDERR = 64 * 1024
SHUTDOWN_GRACE = 1.0


@dataclass(frozen=True)
class PermissionRequest:
    title: str
    kind: str = ""
    detail: str = ""
    options: tuple[dict, ...] = ()


PermissionHandler = Callable[[PermissionRequest], Awaitable[bool]]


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
    for key in ("CommandLine", "command", "cmd", "script"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            details.append(f"Command: {val.strip()[:500]}")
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
    return PermissionRequest(title=title, kind=kind, detail="\n".join(details), options=options)


def choose_permission_outcome(options: tuple[dict, ...], allowed: bool) -> dict:
    def option_id(opt: dict) -> str:
        return _first_str(opt.get("optionId"), opt.get("id"))

    def find_by_kind(*kinds: str) -> str:
        for want in kinds:
            for opt in options:
                if _first_str(opt.get("kind")).lower() == want:
                    oid = option_id(opt)
                    if oid:
                        return oid
        return ""

    def find_by_word(*words: str) -> str:
        for opt in options:
            haystack = " ".join(
                _first_str(opt.get(k)) for k in ("kind", "optionId", "id", "name")
            ).lower()
            if any(word in haystack for word in words):
                oid = option_id(opt)
                if oid:
                    return oid
        return ""

    if allowed:
        chosen = find_by_kind("allow_once", "allow_always") or find_by_word("allow", "approve")
        if not chosen:
            for opt in options:
                chosen = option_id(opt)
                if chosen:
                    break
        if chosen:
            return {"outcome": {"outcome": "selected", "optionId": chosen}}
        return {"outcome": {"outcome": "cancelled"}}

    chosen = find_by_kind("reject_once", "reject_always") or find_by_word("reject", "deny")
    if chosen:
        return {"outcome": {"outcome": "selected", "optionId": chosen}}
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


async def run_acp(
    proc: asyncio.subprocess.Process,
    prompt: str,
    cwd: Path,
    *,
    label: str,
    max_output: int,
    failure: Callable[[str], Exception],
    quota_exc: type[Exception],
    stop: Callable[[asyncio.subprocess.Process], Awaitable[None]],
    activity: Callable[[str], None] = lambda _: None,
    model: Callable[[str], None] = lambda _: None,
    permit: PermissionHandler | None = None,
) -> str:
    next_id = 0
    seen_model = ""
    chunks: list[str] = []
    output_size = 0
    tool_labels: dict[str, str] = {}
    tool_marks: dict[str, str] = {}

    stderr_task = asyncio.create_task(_read_stderr_tail(proc.stderr))

    def report_model(payload) -> None:
        nonlocal seen_model
        name = extract_acp_model(payload)
        if name and name != seen_model:
            seen_model = name
            model(name)

    async def send(payload: dict) -> None:
        data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise failure("closed ACP stdin unexpectedly.") from exc

    def handle_update(params: dict) -> None:
        nonlocal output_size
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        report_model(params)
        report_model(update)
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            text = _content_text(update.get("content"))
            if text:
                output_size += len(text.encode())
                if output_size > max_output:
                    raise failure("CLI output exceeded 2 MiB. Try a smaller task.")
                chunks.append(text)
        elif kind in ("tool_call", "tool_call_update"):
            tool_id = _first_str(update.get("toolCallId"))
            label_text = _activity_label(update, tool_labels.get(tool_id, ""))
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
            if tool_id and tool_marks.get(tool_id) == mark:
                return
            if tool_id:
                tool_marks[tool_id] = mark
            activity(mark + label_text)

    async def handle_request(msg: dict) -> None:
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "session/request_permission":
            request = parse_permission_request(params)
            allowed = bool(await permit(request)) if permit is not None else False
            outcome = choose_permission_outcome(request.options, allowed)
            await send({"jsonrpc": "2.0", "id": req_id, "result": outcome})
        else:
            await send({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            })

    async def call(method: str, params: dict) -> dict:
        nonlocal next_id
        next_id += 1
        req_id = next_id
        await send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            line = await proc.stdout.readline()
            if not line:
                code = await proc.wait()
                stderr = await stderr_task
                if quota_error(stderr):
                    raise quota_exc(f"{label} usage limit reached.")
                detail = stderr[-600:] or "No final response. Check agy login and run wranglr --doctor agy."
                reason = f"exited {code}" if code else "closed ACP connection"
                raise failure(f"{reason}. {detail}".strip())
            stripped = line.strip()
            if not stripped:
                continue
            try:
                msg = json.loads(stripped)
            except ValueError as exc:
                raise failure(f"ACP stream error: {exc}") from exc
            if not isinstance(msg, dict):
                continue
            if "method" in msg:
                if "id" in msg:
                    await handle_request(msg)
                elif msg.get("method") == "session/update":
                    params_obj = msg.get("params")
                    if isinstance(params_obj, dict):
                        handle_update(params_obj)
                continue
            if msg.get("id") == req_id:
                if "error" in msg and msg["error"] is not None:
                    message = _error_message(msg["error"])
                    if quota_error(message):
                        raise quota_exc(f"{label} usage limit reached.")
                    raise failure(message[:600])
                result = msg.get("result")
                return result if isinstance(result, dict) else {}

    async def shutdown(graceful: bool) -> str:
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        if proc.returncode is None:
            if graceful:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=SHUTDOWN_GRACE)
                    if not proc.stdout.at_eof():
                        await proc.stdout.read()
                except TimeoutError:
                    await stop(proc)
            else:
                await stop(proc)
        if not stderr_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(stderr_task), timeout=0.25)
            except TimeoutError:
                stderr_task.cancel()
        results = await asyncio.gather(stderr_task, return_exceptions=True)
        return results[0] if results and isinstance(results[0], str) else ""

    completed = False
    try:
        await call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "wranglr", "version": "0.1"},
        })
        session = await call("session/new", {"cwd": str(cwd), "mcpServers": []})
        report_model(session)
        session_id = _first_str(session.get("sessionId"))
        if not session_id:
            raise failure("ACP session/new returned no sessionId.")
        result = await call("session/prompt", {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": prompt}],
        })
        report_model(result)
        stop_reason = _first_str(result.get("stopReason")).lower()
        reply = "".join(chunks).strip()
        if not reply:
            stderr = await shutdown(graceful=True)
            if quota_error(stderr):
                raise quota_exc(f"{label} usage limit reached.")
            if stop_reason in ("refusal", "cancelled"):
                raise failure(f"stopped ({stop_reason}).")
            detail = stderr[-600:] or "No final response. Check agy login and run wranglr --doctor agy."
            raise failure(f"returned no text. {detail}".strip())
        completed = True
        return reply
    finally:
        await shutdown(graceful=completed)
