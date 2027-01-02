"""Read-only quota snapshots. Never send a model prompt to measure capacity."""

import asyncio
import json
import math
import os
import signal
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

LOW = 5
MAX_AGE = 600


def _number(value, upper=100):
    if type(value) in (float, int) and 0 <= value <= upper:
        return float(value)
    return None


def _timestamp(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value).timestamp()
    return _number(value, 1e12)


@dataclass(frozen=True)
class Window:
    left: float
    reset: float | None = None
    observed: float = field(default_factory=time.time)

    def current(self, now: float) -> float | None:
        if now - self.observed >= MAX_AGE or (self.reset is not None and self.reset <= now):
            return None
        return self.left


@dataclass(frozen=True)
class Usage:
    five: Window | None = None
    week: Window | None = None
    source: str = ""
    blocked: bool = False
    checked: float = field(default_factory=time.time)

    def remaining(self) -> tuple[float | None, float | None]:
        now = time.time()
        if now - self.checked >= MAX_AGE:
            return None, None
        return (self.five.current(now) if self.five else None,
                self.week.current(now) if self.week else None)

    @property
    def capacity(self):
        if self.blocked and time.time() - self.checked < MAX_AGE:
            return 0
        return min((v for v in self.remaining() if v is not None), default=None)


def percent(value) -> str:
    if value is None:
        return "—"
    if 0 < value < 1:
        return "<1%"
    return f"{math.floor(round(value, 8))}%"


def codex_usage(result: dict) -> Usage:
    data = (result.get("rateLimitsByLimitId") or {}).get("codex") or result["rateLimits"]
    windows = {}
    for key in ("primary", "secondary"):
        bucket = data.get(key) or {}
        used = _number(bucket.get("usedPercent"))
        if used is not None:
            windows[bucket.get("windowDurationMins")] = Window(100 - used, _timestamp(bucket.get("resetsAt")))
    denied = result.get("ordinaryUsageAllowed") is False
    return Usage(windows.get(300), windows.get(10080), "Codex", denied)


def agy_usage(result: dict) -> Usage:
    groups = result["command"]["data"]["groups"]
    group = next((g for g in groups if any(b.get("id", "").startswith("gemini-")
                                           for b in g["buckets"])), None)
    if not group:
        return Usage()
    windows = {}
    for bucket in group["buckets"]:
        fraction = _number(bucket.get("remaining_fraction"), 1)
        if fraction is not None:
            windows[bucket["window"]] = Window(100 * fraction, _timestamp(bucket.get("reset_time")))
    return Usage(windows.get("5h"), windows.get("weekly"), "Agy · Gemini")


def claude_usage(limits: dict, checked=None) -> Usage:
    def window(key):
        data = limits.get(key) or {}
        used = _number(data.get("used_percentage"))
        if used is not None:
            return Window(100 - used, _timestamp(data.get("resets_at")),
                          time.time() if checked is None else checked)
        return None

    return Usage(window("five_hour"), window("seven_day"), "Claude Code",
                 checked=time.time() if checked is None else checked)


def claude_event(event: dict, previous: Usage) -> Usage | None:
    if isinstance(event.get("rate_limits"), dict):
        return claude_usage(event["rate_limits"])
    if event.get("type") != "rate_limit_event":
        return None
    info = event.get("rate_limit_info") or {}
    name = info.get("rateLimitType", info.get("rate_limit_type"))
    used = _number(info.get("utilization"), 1)
    if name not in ("five_hour", "seven_day") or used is None:
        return None
    window = Window(100 * (1 - used), _timestamp(info.get("resetsAt", info.get("resets_at"))))
    five, week = previous.remaining()
    return Usage(window if name == "five_hour" else (previous.five if five is not None else None),
                 window if name == "seven_day" else (previous.week if week is not None else None),
                 "Claude Code")


def save_claude_status(directory: Path, payload: dict):
    # Status lines also include paths and session details. Only retain usage numbers.
    snapshot = claude_usage(payload.get("rate_limits") or {})
    data = {}
    for key, window in (("five_hour", snapshot.five), ("seven_day", snapshot.week)):
        if window:
            data[key] = {"used_percentage": 100 - window.left, "resets_at": window.reset}
    if data:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as out:
            json.dump(data, out)
        os.replace(out.name, directory / "claude-usage.json")


async def _rpc(proc, message):
    proc.stdin.write(json.dumps(message).encode() + b"\n")
    await proc.stdin.drain()
    if "id" not in message:
        return
    while line := await proc.stdout.readline():
        try:
            response = json.loads(line)
        except ValueError:
            continue
        if not isinstance(response, dict):
            continue
        if response.get("id") == message["id"]:
            if "result" in response:
                return response["result"]
            raise ValueError(str(response.get("error") or "Missing RPC result"))
    raise EOFError


def _parse_json_output(output: bytes) -> dict:
    text = output.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        decoder = json.JSONDecoder()
        pos = text.find("{")
        while pos >= 0:
            try:
                data, _ = decoder.raw_decode(text, pos)
                if isinstance(data, dict):
                    return data
            except ValueError:
                pass
            pos = text.find("{", pos + 1)
        raise
    if not isinstance(data, dict):
        raise ValueError("Expected JSON object")
    return data


async def read_usage(key: str, binary: str, directory: Path, *,
                     command: tuple[str, ...] = ()) -> Usage | None:
    """Poll installed CLI account commands in a neutral cwd, without reading credentials."""
    if key == "claude":
        cache = directory / "claude-usage.json"
        if not cache.is_file():
            return None
        return claude_usage(json.loads(cache.read_text()), cache.stat().st_mtime)
    if not command and key not in ("codex", "agy"):
        return None
    argv = command or ((binary, "app-server") if key == "codex" else (binary, "usage", "--json"))
    with tempfile.TemporaryDirectory() as cwd:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=1024 * 1024,
        )
        try:
            async with asyncio.timeout(12):
                if command or key == "agy":
                    proc.stdin.close()
                    output = bytearray()
                    while chunk := await proc.stdout.read(65536):
                        output += chunk
                        if len(output) > 1024 * 1024:
                            return None
                    if await proc.wait():
                        return None
                    data = _parse_json_output(output)
                    if command:
                        usage = claude_usage(data)
                        if usage.five or usage.week:
                            return Usage(usage.five, usage.week, "Custom usage command")
                        return None
                    return agy_usage(data)
                client = {"name": "wranglr", "title": "Wranglr", "version": "0.1.0"}
                await _rpc(proc, {"id": 1, "method": "initialize", "params": {"clientInfo": client}})
                await _rpc(proc, {"method": "initialized", "params": {}})
                result = await _rpc(proc, {"id": 2, "method": "account/rateLimits/read",
                                           "params": {"excludeResetCreditDetails": True}})
                return codex_usage(result)
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    async with asyncio.timeout(1):
                        while await proc.stdout.read(65536):
                            pass
                        await proc.wait()
                except asyncio.TimeoutError:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if proc.returncode is None:
                    await proc.communicate()
