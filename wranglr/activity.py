"""Extract tool activity, metrics and the final reply from provider JSON lines."""

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path

from .economics import CallMetrics

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_MAX_NON_JSON_LINES = 24
_MAX_NON_JSON_BYTES = 4096
_MAX_MULTILINE_LINES = 200
_MAX_MULTILINE_BYTES = 256 * 1024


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def parse_json_line(raw: bytes | str) -> tuple[object | None, bool, str]:
    """Decode one stdout line as JSON, retrying once with ANSI escapes stripped."""
    text = raw.decode(errors="replace") if isinstance(raw, (bytes, bytearray)) else raw
    stripped = text.strip()
    if not stripped:
        return None, False, ""
    try:
        return json.loads(stripped), True, stripped
    except ValueError:
        cleaned = strip_ansi(stripped).strip()
        if cleaned != stripped and cleaned:
            try:
                return json.loads(cleaned), True, cleaned
            except ValueError:
                pass
        return None, False, cleaned


def tool_label(name: str, inputs: dict) -> str:
    """Never include raw tool input, arguments, tool results or reasoning in the log."""
    label = name.split("__")[-1].replace("_", " ").capitalize()
    target = inputs.get("file_path") or inputs.get("path")
    if isinstance(target, str):
        return f"{label} · {Path(target).name[:80]}"
    cmd = inputs.get("command")
    if isinstance(cmd, str) and cmd.strip():
        executable = Path(cmd.split()[0]).name
        if re.fullmatch(r"[a-zA-Z0-9._-]{1,32}", executable):
            return f"{label} · {executable}"
    return label


def quota_error(text: str) -> bool:
    # Only use on failed CLI results, never on a successful assistant message.
    return bool(re.search(
        r"usage[_ ]?limit[_ ]?(?:reached|exceeded)|(?:hit|reached|exceeded) (?:your |the )?"
        r"(?:weekly |five.hour |5.hour )?(?:usage |subscription |plan |claude )?limit\b|"
        r"quota[_ ]?(?:exceeded|exhausted|reached)|insufficient_quota|credits_depleted|"
        r"(?:weekly|5h|five.hour) (?:rate )?limit (?:reached|exceeded)", text, re.I))


def _first_str(*values) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _nested_model(event: dict, *keys: str) -> str:
    for key in keys:
        part = event.get(key)
        if isinstance(part, dict):
            name = _first_str(part.get("model"))
            if name:
                return name
    return ""


class Stream:
    def __init__(self, activity: Callable[[str], None], usage: Callable = lambda _: None,
                 model: Callable[[str], None] = lambda _: None,
                 metrics: Callable[[dict], None] | None = None):
        self.emit = activity
        self.usage = usage
        self.on_model = model
        self.on_metrics = metrics
        self._metrics = CallMetrics()
        self._phase = ""
        self.model = ""
        self.session_id = ""
        self.limited = False
        self.text = ""
        self.error = ""
        self.saw_json = False
        self.non_json: list[str] = []
        self._non_json_bytes = 0

    def _record_non_json(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned or len(self.non_json) >= _MAX_NON_JSON_LINES:
            return
        remaining = _MAX_NON_JSON_BYTES - self._non_json_bytes
        if remaining <= 0:
            return
        snippet = cleaned[:remaining]
        self.non_json.append(snippet)
        self._non_json_bytes += len(snippet)

    def _set_phase(self, phase: str, label: str) -> None:
        if self._phase != phase:
            self._phase = phase
            self.emit(label)

    @property
    def metrics(self) -> dict:
        return self._metrics.summary()

    def emit_metrics(self) -> dict:
        return self._metrics.emit(self.on_metrics)

    def _report_model(self, name) -> None:
        cleaned = _first_str(name)
        if cleaned and cleaned != self.model:
            self.model = cleaned
            self.on_model(cleaned)

    def agy(self, event: dict) -> None:
        # Agy sends deltas, tool records and a separate, authoritative result.
        # Never pass an unfinished response to the delegation parser.
        self._metrics.add_event(event)
        kind = event.get("event")
        payload = event.get(kind) if isinstance(kind, str) and isinstance(event.get(kind), dict) else {}
        self._report_model(_first_str(payload.get("model"), payload.get("model_name"), event.get("model")))
        if kind == "step_update":
            step = event.get("step_update")
            if not isinstance(step, dict):
                return
            step_type = step.get("step_type")
            if step_type in ("thought", "thinking", "reasoning"):
                self._set_phase("thinking", "… Thinking")
                return
            if step_type in ("response", "message", "text"):
                self._set_phase("drafting", "✎ Drafting response")
                return
            if step_type != "tool":
                return
            info = step.get("tool_info")
            info = info if isinstance(info, dict) else {}
            name = _first_str(step.get("tool_name"), info.get("name"), "tool")
            mark = "× " if info.get("error") else "✓ " if step.get("state") == "DONE" else "› "
            self._phase = ""
            self.emit(mark + tool_label(name, {}))
        elif event["event"] == "result":
            result = event.get("result")
            if not isinstance(result, dict):
                self.error = str(result or "Missing Agy result status")
                return
            status = result.get("status")
            response = result.get("response")
            if status != "SUCCESS" or result.get("error"):
                message = result.get("error")
                if isinstance(message, dict):
                    message = message.get("message")
                if status == "WAITING" and not message:
                    message = "Waiting for input. Open agy in this project to resolve the prompt."
                self.error = str(message or status or "Missing Agy result status")
            elif isinstance(response, str):
                self.text = response

    def process(self, event: dict) -> None:
        if "event" in event and "type" not in event:
            self.agy(event)
            return
        self._metrics.add_event(event)
        kind = event.get("type")
        # Only trust top-level session metadata. Tool output and assistant
        # messages must never select the session to resume.
        if kind == "thread.started":
            self.session_id = _first_str(event.get("thread_id"))
        elif kind == "result" or (kind == "system" and event.get("subtype") == "init"):
            self.session_id = _first_str(event.get("session_id"), self.session_id)
        model_name = _first_str(
            event.get("model"),
            _nested_model(event, "init", "message", "thread", "turn", "item", "session"),
        )
        if not model_name and kind == "result":
            usage_map = event.get("modelUsage")
            if isinstance(usage_map, dict):
                model_name = _first_str(*usage_map.keys())
        self._report_model(model_name)
        if "rate_limits" in event or kind == "rate_limit_event":
            self.usage(event)
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info")
            if isinstance(info, dict) and info.get("status") == "rejected":
                self.limited = True
        if kind == "assistant" and event.get("error") == "rate_limit":
            self.limited = True
        if kind in ("item.started", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                return
            action = item.get("type")
            if action == "reasoning" and kind == "item.started":
                self._set_phase("thinking", "… Thinking")
            elif action == "agent_message" and kind == "item.started":
                self._set_phase("drafting", "✎ Drafting response")
            elif action == "agent_message" and kind == "item.completed":
                text = item.get("text")
                if isinstance(text, str):
                    self.text = text
            elif action in ("command_execution", "mcp_tool_call", "file_change",
                            "web_search", "collab_tool_call"):
                name = _first_str(item.get("tool"), "run" if action == "command_execution" else action)
                mark = "› " if kind == "item.started" else "✓ "
                if item.get("status") == "failed" or item.get("exit_code"):
                    mark = "× "
                self._phase = ""
                self.emit(mark + tool_label(name, item))
        elif kind == "content_block_start":
            block = event.get("content_block")
            block_type = block.get("type") if isinstance(block, dict) else None
            if block_type == "thinking":
                self._set_phase("thinking", "… Thinking")
            elif block_type == "text":
                self._set_phase("drafting", "✎ Drafting response")
        elif kind == "assistant":
            message = event.get("message")
            blocks = message.get("content", []) if isinstance(message, dict) else []
            if isinstance(blocks, str):
                self.text = blocks
                if blocks.strip():
                    self._set_phase("drafting", "✎ Drafting response")
                return
            if not isinstance(blocks, list):
                return
            texts = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "thinking":
                    self._set_phase("thinking", "… Thinking")
                elif block.get("type") == "tool_use":
                    self._phase = ""
                    tool_input = block.get("input")
                    self.emit("› " + tool_label(
                        _first_str(block.get("name"), "tool"),
                        tool_input if isinstance(tool_input, dict) else {},
                    ))
                elif block.get("type") == "text":
                    text = block.get("text")
                    if isinstance(text, str):
                        texts.append(text)
                        if text.strip():
                            self._set_phase("drafting", "✎ Drafting response")
            if texts:
                self.text = "\n".join(texts)
        elif kind == "result":
            result = event.get("result")
            if event.get("is_error"):
                self.error = str(result or "Provider reported failure")
            elif isinstance(result, str) and result:
                # A CLI can recover internally. Do not retry a successful task.
                self.limited = False
                self.text = result
        elif kind == "turn.failed":
            error = event.get("error", {})
            self.error = str(error.get("message") if isinstance(error, dict) else error)
            self.limited |= quota_error(str(error))

    async def read(self, stream: asyncio.StreamReader) -> str:
        pending: list[str] = []
        pending_bytes = 0
        try:
            while line := await stream.readline():
                event, ok, cleaned = parse_json_line(line)
                if not cleaned:
                    continue
                if ok:
                    if pending:
                        self._record_non_json("\n".join(pending))
                        pending.clear()
                        pending_bytes = 0
                    self.saw_json = True
                    if isinstance(event, dict):
                        self.process(event)
                    continue
                if pending:
                    pending.append(cleaned)
                    pending_bytes += len(cleaned) + 1
                    try:
                        combined = json.loads("\n".join(pending))
                    except ValueError:
                        if len(pending) >= _MAX_MULTILINE_LINES or pending_bytes > _MAX_MULTILINE_BYTES:
                            self._record_non_json("\n".join(pending))
                            pending.clear()
                            pending_bytes = 0
                        continue
                    pending.clear()
                    pending_bytes = 0
                    self.saw_json = True
                    if isinstance(combined, dict):
                        self.process(combined)
                    continue
                if cleaned.startswith("{"):
                    pending.append(cleaned)
                    pending_bytes = len(cleaned)
                else:
                    self._record_non_json(cleaned)
            if pending:
                self._record_non_json("\n".join(pending))
        finally:
            self.emit_metrics()
        if self.limited or quota_error(self.error):
            raise ValueError("Usage limit reached")
        if self.error:
            raise ValueError(self.error[:600])
        return self.text.strip()
