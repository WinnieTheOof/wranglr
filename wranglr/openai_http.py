"""Stdlib OpenAI-compatible HTTP/HTTPS adapter for local and tailnet inference servers."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import auth

MAX_MESSAGES = 24
MAX_HISTORY_CHARS = 64_000


def validate_endpoint(url: str) -> str:
    """Validate and normalize an HTTP/HTTPS inference base URL."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Expected a non-empty endpoint URL.")
    cleaned = url.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Endpoint URL contains control characters.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Endpoint URL must use http:// or https://.")
    if not parsed.hostname:
        raise ValueError("Endpoint URL must include a hostname.")
    if parsed.username or parsed.password:
        raise ValueError("Put API keys in api_key_env instead of the endpoint URL.")
    return cleaned.rstrip("/")


def _api_urls(endpoint: str) -> tuple[str, str, str]:
    """Return (chat_completions_url, models_url, ollama_tags_url)."""
    base = validate_endpoint(endpoint)
    parsed = urllib.parse.urlsplit(base)
    root = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        chat_url = base
        prefix = base[: -len("/chat/completions")]
        models_url = f"{prefix}/models"
    elif path.endswith("/v1"):
        chat_url = f"{base}/chat/completions"
        models_url = f"{base}/models"
    elif path:
        chat_url = f"{base}/chat/completions"
        models_url = f"{base}/models"
    else:
        chat_url = f"{base}/v1/chat/completions"
        models_url = f"{base}/v1/models"
    tags_url = f"{root}/api/tags"
    return chat_url, models_url, tags_url


def _headers(api_key: str = "") -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "wranglr/0.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _extract_models_payload(data: Any) -> list[str]:
    models: list[str] = []
    if isinstance(data, dict):
        items = data.get("data")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"].strip():
                    models.append(item["id"].strip())
        ollama_items = data.get("models")
        if not models and isinstance(ollama_items, list):
            for item in ollama_items:
                if isinstance(item, dict):
                    name = item.get("name") or item.get("model")
                    if isinstance(name, str) and name.strip():
                        models.append(name.strip())
    return list(dict.fromkeys(models))


def list_models(endpoint: str, *, api_key: str = "", timeout: float = 4.0) -> list[str]:
    """Query /v1/models (falling back to Ollama /api/tags) and return available model IDs."""
    _, models_url, tags_url = _api_urls(endpoint)
    headers = {"Accept": "application/json", "User-Agent": "wranglr/0.1"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last_err: Exception | None = None
    succeeded = False
    for url in dict.fromkeys((models_url, tags_url)):
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(256 * 1024)
            data = json.loads(raw.decode("utf-8", errors="replace"))
            succeeded = True
            models = _extract_models_payload(data)
            if models:
                return models
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            last_err = exc
            continue
    if succeeded:
        return []
    if last_err is not None:
        raise last_err
    return []


def _extract_usage(payload: Any) -> dict[str, int | float]:
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    out: dict[str, int | float] = {}
    inp = usage.get("prompt_tokens") if "prompt_tokens" in usage else payload.get("prompt_eval_count")
    out_tok = usage.get("completion_tokens") if "completion_tokens" in usage else payload.get("eval_count")
    details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached = details.get("cached_tokens", usage.get("cached_tokens"))
    if isinstance(inp, int) and not isinstance(inp, bool) and inp >= 0:
        out["input_tokens"] = inp
    if isinstance(out_tok, int) and not isinstance(out_tok, bool) and out_tok >= 0:
        out["output_tokens"] = out_tok
    if isinstance(cached, int) and not isinstance(cached, bool) and cached >= 0:
        out["cached_tokens"] = cached
    return out


def _trim_messages(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    trimmed = list(messages[-MAX_MESSAGES:])
    while len(trimmed) > 2 and sum(len(m.get("content", "")) for m in trimmed) > MAX_HISTORY_CHARS:
        trimmed.pop(0)
    return trimmed


def _http_error_hint(label: str, host: str, code: int, detail: str) -> str:
    if code == 502:
        return (
            f"{label} returned HTTP 502 Bad Gateway ({host}). "
            "Tailscale Serve reached the machine, but the local inference server behind it appears stopped."
        )
    if code in (401, 403):
        return f"{label} rejected credentials (HTTP {code}) on {host}. Check api_key_env."
    if code == 404:
        return f"{label} endpoint not found (HTTP 404) on {host}. Check the endpoint path or MagicDNS hostname."
    snippet = " ".join(detail.split())[:300]
    return f"{label} returned HTTP {code} on {host}. {snippet}".strip()


def _post_chat(
    url: str,
    payload: dict[str, Any],
    api_key: str,
    *,
    timeout: float | None,
    max_output: int,
    on_progress: Callable[[int], None],
    cancel_state: dict[str, Any],
    tools: list[dict[str, Any]] | None = None,
) -> tuple[str, dict[str, int | float], str]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    effective_timeout = timeout if (timeout is not None and timeout > 0) else None
    connect_timeout = 30.0 if effective_timeout is None else min(effective_timeout, 30.0)

    if parsed.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            host, port, timeout=connect_timeout, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
    cancel_state["conn"] = conn

    try:
        conn.connect()
        if conn.sock is not None:
            conn.sock.settimeout(effective_timeout)
        conn.request("POST", path, body=body, headers=_headers(api_key))
        resp = conn.getresponse()
        status = resp.status
        content_type = (resp.getheader("Content-Type") or "").lower()
        if status >= 400:
            try:
                detail = resp.read(32 * 1024).decode("utf-8", errors="replace")
            except OSError:
                detail = ""
            raise _RemoteHTTPError(status, detail)

        if "text/event-stream" not in content_type and not payload.get("stream"):
            raw = resp.read(max_output + 1)
            if len(raw) > max_output:
                raise ValueError("Inference response exceeded 2 MiB.")
            return _parse_json_or_ndjson(raw.decode("utf-8", errors="replace"), tools=tools)

        # Read SSE or fallback JSON/NDJSON if server ignored stream=True.
        chunks: list[str] = []
        raw_non_sse = bytearray()
        usage_metrics: dict[str, int | float] = {}
        seen_model = ""
        total_bytes = 0
        last_report = time.monotonic()
        sse_data_buf: list[str] = []
        tool_calls: dict[int, dict[str, str]] = {}

        def process_sse_event(event: Any) -> None:
            nonlocal seen_model, total_bytes, last_report
            if not isinstance(event, dict):
                return
            if event.get("error"):
                raise ValueError(_format_server_error(event["error"]))
            if isinstance(event.get("model"), str) and event["model"].strip():
                seen_model = event["model"].strip()
            ev_usage = _extract_usage(event)
            if ev_usage:
                usage_metrics.update(ev_usage)
            content = _extract_stream_content(event)
            if content:
                total_bytes += len(content.encode("utf-8"))
                if total_bytes > max_output:
                    raise ValueError("Inference output exceeded 2 MiB. Try a smaller task.")
                chunks.append(content)
                now = time.monotonic()
                if now - last_report >= 1.5:
                    last_report = now
                    on_progress(total_bytes)
            choices = event.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                delta = choices[0].get("delta")
                calls = delta.get("tool_calls") if isinstance(delta, dict) else None
                if isinstance(calls, list):
                    for call in calls:
                        if not isinstance(call, dict):
                            continue
                        index = call.get("index", 0)
                        if not isinstance(index, int):
                            continue
                        item = tool_calls.setdefault(index, {"name": "", "arguments": ""})
                        fn = call.get("function")
                        if isinstance(fn, dict):
                            if isinstance(fn.get("name"), str):
                                item["name"] += fn["name"]
                            if isinstance(fn.get("arguments"), str):
                                item["arguments"] += fn["arguments"]

        def flush_sse_buffer() -> bool:
            if not sse_data_buf:
                return False
            joined = "\n".join(sse_data_buf).strip()
            sse_data_buf.clear()
            if not joined or joined == "[DONE]":
                return joined == "[DONE]"
            try:
                event = json.loads(joined)
            except ValueError:
                return False
            process_sse_event(event)
            return False

        while True:
            if cancel_state.get("cancelled"):
                raise asyncio.CancelledError()
            line = resp.readline(65536)
            if not line:
                flush_sse_buffer()
                break
            if (
                "text/event-stream" not in content_type
                and not chunks
                and not sse_data_buf
                and not line.startswith((b"data:", b"event:", b"id:", b"retry:", b":", b"\n", b"\r"))
            ):
                raw_non_sse.extend(line)
                rest = resp.read(max_output - len(raw_non_sse) + 1)
                raw_non_sse.extend(rest)
                if len(raw_non_sse) > max_output:
                    raise ValueError("Inference response exceeded 2 MiB.")
                return _parse_json_or_ndjson(raw_non_sse.decode("utf-8", errors="replace"), tools=tools)
            text_line = line.decode("utf-8", errors="replace").strip()
            if not text_line:
                if flush_sse_buffer():
                    break
                continue
            if text_line.startswith(":"):
                continue
            if not text_line.startswith("data:"):
                continue
            data_str = text_line[5:].strip()
            if data_str == "[DONE]":
                sse_data_buf.clear()
                break
            if not sse_data_buf:
                try:
                    event = json.loads(data_str)
                except ValueError:
                    if data_str:
                        sse_data_buf.append(data_str)
                    continue
                process_sse_event(event)
            else:
                sse_data_buf.append(data_str)
                joined = "\n".join(sse_data_buf)
                try:
                    event = json.loads(joined)
                except ValueError:
                    if sum(len(part) for part in sse_data_buf) > max_output:
                        sse_data_buf.clear()
                    continue
                sse_data_buf.clear()
                process_sse_event(event)
        if tool_calls:
            reply = _tool_call_result(tool_calls)
            return reply, usage_metrics, seen_model
        return "".join(chunks).strip(), usage_metrics, seen_model
    finally:
        cancel_state["conn"] = None
        try:
            conn.close()
        except OSError:
            pass


class _RemoteHTTPError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _format_server_error(error: Any) -> str:
    if isinstance(error, dict):
        msg = error.get("message") or error.get("detail") or error.get("error") or error
    else:
        msg = error
    return f"Inference server error: {str(msg).strip()[:300]}"


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _extract_stream_content(event: dict[str, Any]) -> str:
    choices = event.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        choice = choices[0]
        delta = choice.get("delta")
        if isinstance(delta, dict):
            text = _content_to_text(delta.get("content"))
            if text:
                return text
        msg = choice.get("message")
        if isinstance(msg, dict):
            text = _content_to_text(msg.get("content"))
            if text:
                return text
        if isinstance(choice.get("text"), str) and choice["text"]:
            return choice["text"]
    msg = event.get("message")
    if isinstance(msg, dict):
        text = _content_to_text(msg.get("content"))
        if text:
            return text
    if isinstance(event.get("response"), str) and event["response"]:
        return event["response"]
    return ""


def _tool_call_result(calls: dict[int, Any] | list[Any]) -> str:
    items = calls.values() if isinstance(calls, dict) else calls
    for call in items:
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        if isinstance(fn, dict):
            name, args = fn.get("name"), fn.get("arguments")
        else:
            name, args = call.get("name"), call.get("arguments")
        if name == "delegate_tasks" and isinstance(args, str):
            value = json.loads(args)
            if isinstance(value, dict):
                return json.dumps(value, ensure_ascii=False)
    raise ValueError("Inference server returned an unsupported tool call.")


def _parse_json_or_ndjson(raw_text: str, *, tools: list[dict[str, Any]] | None = None) -> tuple[str, dict[str, int | float], str]:
    stripped = raw_text.lstrip("\ufeff").strip()
    if not stripped:
        raise ValueError("Inference server returned an empty response.")
    try:
        data = json.loads(stripped)
    except ValueError:
        chunks: list[str] = []
        metrics: dict[str, int | float] = {}
        seen_model = ""
        parsed_any = False
        for line in stripped.splitlines():
            part = line.strip()
            if not part:
                continue
            try:
                event = json.loads(part)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            parsed_any = True
            if event.get("error"):
                raise ValueError(_format_server_error(event["error"]))
            if isinstance(event.get("model"), str) and event["model"].strip():
                seen_model = event["model"].strip()
            ev_usage = _extract_usage(event)
            if ev_usage:
                metrics.update(ev_usage)
            text = _extract_stream_content(event)
            if text:
                chunks.append(text)
        if parsed_any:
            result = "".join(chunks).strip()
            if result:
                return result, metrics, seen_model
            raise ValueError("Inference server returned no text.")
        snippet = " ".join(stripped.split())[:200]
        raise ValueError(f"Inference server returned invalid JSON: {snippet}")
    return _parse_full_response(data, tools=tools)


def _parse_full_response(data: Any, *, tools: list[dict[str, Any]] | None = None) -> tuple[str, dict[str, int | float], str]:
    if not isinstance(data, dict):
        raise ValueError("Inference server returned non-JSON object.")
    if data.get("error"):
        raise ValueError(_format_server_error(data["error"]))
    seen_model = data.get("model", "") if isinstance(data.get("model"), str) else ""
    metrics = _extract_usage(data)
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            calls = msg.get("tool_calls")
            if isinstance(calls, list) and tools:
                return _tool_call_result(calls), metrics, seen_model
            text = _content_to_text(msg.get("content"))
            if text.strip():
                return text.strip(), metrics, seen_model
        text = choices[0].get("text")
        if isinstance(text, str):
            return text.strip(), metrics, seen_model
    # Native Ollama /api/chat shape fallback.
    msg = data.get("message")
    if isinstance(msg, dict):
        text = _content_to_text(msg.get("content"))
        if text.strip():
            return text.strip(), metrics, seen_model
    if isinstance(data.get("response"), str) and data["response"].strip():
        return data["response"].strip(), metrics, seen_model
    raise ValueError("Inference server returned no text.")


async def run_openai(
    provider,
    prompt: str,
    cwd: Path,
    *,
    provider_key: str = "",
    requested_model: str = "",
    activity: Callable[[str], None] = lambda _: None,
    model: Callable[[str], None] = lambda _: None,
    metrics: Callable[[dict], None] | None = None,
    session=None,
    timeout: float | None = None,
    max_output: int = 2 * 1024 * 1024,
    error_cls: type[Exception] = RuntimeError,
    tools: list[dict[str, Any]] | None = None,
) -> str:
    """Send a prompt to an OpenAI-compatible HTTP/HTTPS endpoint (local, tailnet, or cloud)."""
    if not provider.endpoint:
        raise error_cls(f"{provider.label} has no endpoint configured.")
    endpoint = validate_endpoint(provider.endpoint)
    parsed = urllib.parse.urlsplit(endpoint)
    host = parsed.netloc
    lookup_key = provider_key or provider.key or provider.label.lower()
    api_key = auth.get_key(lookup_key, api_key_env=provider.api_key_env)
    chat_url, _, _ = _api_urls(endpoint)

    desired_model = (requested_model or "").strip() or (provider.model or "").strip()
    chosen_model = desired_model
    has_catalog_or_switch = bool(
        getattr(provider, "switch_command", ())
        or getattr(provider, "models_dir", "")
        or getattr(provider, "models_command", ())
        or getattr(provider, "models", ())
    )
    if desired_model and (getattr(provider, "switch_command", ()) or (requested_model and has_catalog_or_switch)):
        from . import local_models
        try:
            chosen_model = await local_models.ensure_model(
                provider,
                desired_model,
                provider_key=lookup_key,
                api_key=api_key,
                activity=activity,
                error_cls=error_cls,
            )
        except ValueError as exc:
            raise error_cls(str(exc)) from exc
        model(chosen_model)
    elif desired_model:
        model(chosen_model)
    else:
        activity(f"› Querying models · {host}")
        try:
            models = await asyncio.to_thread(list_models, endpoint, api_key=api_key, timeout=5.0)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(16 * 1024).decode("utf-8", errors="replace")
            except OSError:
                pass
            raise error_cls(_http_error_hint(provider.label, host, exc.code, detail)) from exc
        except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError) as exc:
            raise error_cls(f"Could not reach {provider.label} at {host}: {exc}") from exc
        if not models:
            raise error_cls(
                f"{provider.label} at {host} is reachable, but no model is currently loaded. "
                "Load a model on the server or set model in providers.toml and retry."
            )
        chosen_model = models[0]
        model(chosen_model)

    history = list(session.messages) if (session is not None and session.messages) else []
    messages = _trim_messages([*history, {"role": "user", "content": prompt}])

    loop = asyncio.get_running_loop()
    cancel_state: dict[str, Any] = {"cancelled": False, "conn": None}

    def on_progress(byte_count: int) -> None:
        loop.call_soon_threadsafe(activity, f"› Streaming · {host} ({byte_count} B)")

    effective_timeout = timeout if (timeout is not None and timeout > 0) else None
    activity(f"› Request · {host}")
    started = time.monotonic()

    def execute_sync() -> tuple[str, dict[str, int | float], str]:
        body: dict[str, Any] = {
            "model": chosen_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        post_args = {"timeout": effective_timeout, "max_output": max_output,
                     "on_progress": on_progress, "cancel_state": cancel_state}
        if tools:
            post_args["tools"] = tools
        try:
            return _post_chat(chat_url, body, api_key, **post_args)
        except _RemoteHTTPError as exc:
            if exc.status in (400, 422) and "stream_options" in (exc.detail or "").lower():
                body.pop("stream_options", None)
                return _post_chat(chat_url, body, api_key, **post_args)
            raise

    try:
        async with asyncio.timeout(effective_timeout):
            reply, call_metrics, seen_model = await asyncio.to_thread(execute_sync)
    except asyncio.CancelledError:
        cancel_state["cancelled"] = True
        conn = cancel_state.get("conn")
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        raise
    except TimeoutError as exc:
        cancel_state["cancelled"] = True
        conn = cancel_state.get("conn")
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if effective_timeout is None:
            raise error_cls(f"{provider.label} timed out ({host}): {exc}") from exc
        if effective_timeout >= 60:
            raise error_cls(f"{provider.label} timed out after {int(effective_timeout // 60)} minutes.") from exc
        raise error_cls(f"{provider.label} timed out after {effective_timeout:g}s.") from exc
    except _RemoteHTTPError as exc:
        raise error_cls(_http_error_hint(provider.label, host, exc.status, exc.detail)) from exc
    except (OSError, socket.timeout, http.client.HTTPException, ValueError) as exc:
        raise error_cls(f"{provider.label} request failed ({host}): {exc}") from exc

    if seen_model and seen_model != chosen_model:
        model(seen_model)
    if metrics is not None and call_metrics:
        metrics(call_metrics)
    if not reply:
        raise error_cls(f"{provider.label} returned an empty response from {host}.")

    elapsed = max(0.01, time.monotonic() - started)
    out_tok = call_metrics.get("output_tokens")
    if isinstance(out_tok, int) and out_tok > 0:
        activity(f"✓ Responded · {out_tok} tok ({out_tok / elapsed:.1f} tok/s)")
    else:
        activity(f"✓ Responded · {elapsed:.1f}s")

    if session is not None:
        session.messages = _trim_messages([*messages, {"role": "assistant", "content": reply}])
    return reply
