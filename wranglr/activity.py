"""Extract tool activity and the final reply from provider JSON lines."""

import asyncio
import json
import re
from collections.abc import Callable
from pathlib import Path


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


class Stream:
    def __init__(self, activity: Callable[[str], None], usage: Callable = lambda _: None):
        self.emit = activity
        self.usage = usage
        self.limited = False
        self.text = ""
        self.error = ""

    def agy(self, event: dict) -> None:
        # Agy sends deltas, tool records and a separate, authoritative result.
        # Never pass an unfinished response to the delegation parser.
        if event["event"] == "step_update":
            step = event.get("step_update") or {}
            if step.get("step_type") != "tool":
                return
            info = step.get("tool_info") or {}
            name = step.get("tool_name") or info.get("name") or "tool"
            mark = "× " if info.get("error") else "✓ " if step.get("state") == "DONE" else "› "
            self.emit(mark + tool_label(name, {}))
        elif event["event"] == "result":
            result = event.get("result") or {}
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
        kind = event.get("type")
        if "rate_limits" in event or kind == "rate_limit_event":
            self.usage(event)
        if kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if info.get("status") == "rejected":
                self.limited = True
        if kind == "assistant" and event.get("error") == "rate_limit":
            self.limited = True
        if kind in ("item.started", "item.completed"):
            item = event.get("item") or {}
            action = item.get("type")
            if action == "agent_message" and kind == "item.completed":
                self.text = item.get("text", "")
            elif action in ("command_execution", "mcp_tool_call", "file_change",
                            "web_search", "collab_tool_call"):
                name = item.get("tool") or ("run" if action == "command_execution" else action)
                mark = "› " if kind == "item.started" else "✓ "
                if item.get("status") == "failed" or item.get("exit_code"):
                    mark = "× "
                self.emit(mark + tool_label(name, item))
        elif kind == "assistant":
            blocks = (event.get("message") or {}).get("content", [])
            if isinstance(blocks, str):
                self.text = blocks
                return
            texts = []
            for block in blocks:
                if block.get("type") == "tool_use":
                    self.emit("› " + tool_label(block.get("name", "tool"), block.get("input") or {}))
                elif block.get("type") == "text":
                    texts.append(block.get("text", ""))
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
        while line := await stream.readline():
            if not line.strip():
                continue
            event = json.loads(line)
            if isinstance(event, dict):
                self.process(event)
        if self.limited or quota_error(self.error):
            raise ValueError("Usage limit reached")
        if self.error:
            raise ValueError(self.error[:600])
        return self.text.strip()
