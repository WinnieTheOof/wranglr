"""Discover and configure Tailscale tailnet inference servers (Ollama, llama.cpp, LM Studio, vLLM)."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import auth
from .openai_http import _extract_models_payload, validate_endpoint

TAILSCALE_PATHS = (
    "/Applications/Tailscale.app/Contents/MacOS/tailscale",
    "/usr/bin/tailscale",
    "/usr/local/bin/tailscale",
)

# Common inference ports/schemes exposed on local tailnet machines (direct or via Tailscale Serve).
CANDIDATE_ROUTES: tuple[tuple[str, int | None, str], ...] = (
    ("http", 47832, "strata-sharing"),
    ("http", 8080, "strata"),
    ("http", 8081, "strata"),
    ("https", None, "https-serve"),
    ("https", 8443, "https-8443"),
    ("http", 1234, "lmstudio"),
    ("http", 8000, "vllm"),
    ("http", 11434, "ollama"),
)

CONNECT_PRESETS: dict[str, tuple[str, str, str]] = {
    "strata": ("http://127.0.0.1:47832/v1", "Strata", "Strata local sharing"),
    "ollama": ("http://127.0.0.1:11434/v1", "Ollama", "Local Ollama"),
    "lmstudio": ("http://127.0.0.1:1234/v1", "LM Studio", "Local LM Studio"),
    "llamacpp": ("http://127.0.0.1:8080/v1", "llama.cpp", "Local llama-server"),
    "openrouter": ("https://openrouter.ai/api/v1", "OpenRouter", "OpenRouter API"),
    "groq": ("https://api.groq.com/openai/v1", "Groq", "Groq API"),
    "together": ("https://api.together.xyz/v1", "Together", "Together AI"),
    "fireworks": ("https://api.fireworks.ai/inference/v1", "Fireworks", "Fireworks AI"),
    "openai": ("https://api.openai.com/v1", "OpenAI", "OpenAI API"),
}


@dataclass(frozen=True)
class TailnetPeer:
    hostname: str
    dns_name: str
    ips: tuple[str, ...]
    os: str
    online: bool
    is_self: bool = False

    @property
    def host(self) -> str:
        return self.dns_name or (self.ips[0] if self.ips else self.hostname)

    @property
    def slug(self) -> str:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", self.hostname.lower()).strip("-")
        if not cleaned or not cleaned[0].isalpha():
            cleaned = "node-" + (cleaned or "gpu")
        return cleaned[:24]


@dataclass(frozen=True)
class DiscoveredEndpoint:
    peer: TailnetPeer
    endpoint: str
    status: str  # "ready", "auth_required", or "backend_down"
    kind: str
    models: tuple[str, ...] = ()
    detail: str = ""


def find_tailscale() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for path in TAILSCALE_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def list_peers(*, timeout: float = 4.0) -> list[TailnetPeer]:
    """Return online Tailscale peers from `tailscale status --json`."""
    binary = find_tailscale()
    if not binary:
        raise ValueError("Tailscale CLI not found. Install Tailscale or configure endpoint URLs manually in providers.toml.")
    try:
        res = subprocess.run(
            [binary, "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Could not query Tailscale status: {exc}") from exc
    if res.returncode != 0:
        msg = res.stderr.decode("utf-8", errors="replace").strip()[-240:]
        raise ValueError(msg or "Tailscale status failed. Ensure Tailscale is running and signed in.")
    try:
        payload = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise ValueError(f"Invalid Tailscale status JSON: {exc}") from exc

    peers: list[TailnetPeer] = []

    def add_node(node: dict, *, is_self: bool) -> None:
        if not isinstance(node, dict):
            return
        hostname = str(node.get("HostName") or "").strip()
        dns = str(node.get("DNSName") or "").strip().rstrip(".")
        ips = tuple(str(ip) for ip in (node.get("TailscaleIPs") or ()) if isinstance(ip, str) and "." in ip)
        os_name = str(node.get("OS") or "").strip()
        online = True if is_self else bool(node.get("Online", False))
        if hostname or dns or ips:
            peers.append(TailnetPeer(hostname or dns or ips[0], dns, ips, os_name, online, is_self=is_self))

    for node in (payload.get("Peer") or {}).values():
        add_node(node, is_self=False)
    if isinstance(payload.get("Self"), dict):
        add_node(payload["Self"], is_self=True)
    return peers


def probe_route(peer: TailnetPeer, scheme: str, port: int | None, kind: str, *,
                timeout: float = 1.5) -> DiscoveredEndpoint | None:
    """Probe a single scheme/port on a tailnet peer for OpenAI / Ollama inference endpoints."""
    host = peer.host
    netloc = f"{host}:{port}" if port else host
    base_v1 = f"{scheme}://{netloc}/v1"
    urls = [f"{base_v1}/models"]
    if kind in ("ollama", "https-serve"):
        urls.append(f"{scheme}://{netloc}/api/tags")

    headers = {"Accept": "application/json", "User-Agent": "wranglr/0.1"}
    saved_key = auth.get_key(peer.slug)
    if saved_key:
        headers["Authorization"] = f"Bearer {saved_key}"
    saw_502 = False
    saw_auth = False
    for url in urls:
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(128 * 1024)
            data = json.loads(raw.decode("utf-8", errors="replace"))
            models = tuple(_extract_models_payload(data))
            if models or (isinstance(data, dict) and ("data" in data or "models" in data)):
                return DiscoveredEndpoint(
                    peer=peer,
                    endpoint=base_v1,
                    status="ready",
                    kind=kind,
                    models=models,
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 502:
                saw_502 = True
            elif exc.code in (401, 403):
                saw_auth = True
            continue
        except (urllib.error.URLError, OSError, ValueError):
            continue

    if saw_auth:
        return DiscoveredEndpoint(
            peer=peer,
            endpoint=base_v1,
            status="auth_required",
            kind=kind,
            detail="Inference server is up (HTTP 401/403) and requires a Bearer API key (set api_key_env).",
        )
    if saw_502:
        return DiscoveredEndpoint(
            peer=peer,
            endpoint=base_v1,
            status="backend_down",
            kind=kind,
            detail="Tailscale Serve proxy is active (HTTP 502), but the local inference server is stopped.",
        )
    return None


def scan(peer_filter: str = "", *, timeout: float = 1.5, include_self: bool = False) -> tuple[list[TailnetPeer], list[DiscoveredEndpoint]]:
    """Concurrently probe online tailnet peers for OpenAI/Ollama inference servers."""
    all_peers = list_peers()
    query = peer_filter.strip().lower()
    targets = [
        p for p in all_peers
        if p.online
        and (include_self or not p.is_self)
        and p.os.lower() not in ("ios", "android")
        and (not query or query in p.hostname.lower() or query in p.dns_name.lower() or query in p.ips)
    ]
    found: list[DiscoveredEndpoint] = []
    if not targets:
        return all_peers, found

    tasks = [(peer, scheme, port, kind) for peer in targets for scheme, port, kind in CANDIDATE_ROUTES]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(tasks))) as pool:
        futures = [pool.submit(probe_route, peer, scheme, port, kind, timeout=timeout)
                   for peer, scheme, port, kind in tasks]
        for fut in concurrent.futures.as_completed(futures):
            try:
                hit = fut.result()
            except Exception:
                continue
            if hit is not None:
                found.append(hit)

    order = {"ready": 0, "auth_required": 1, "backend_down": 2}
    found.sort(key=lambda item: (order.get(item.status, 3), item.peer.hostname.lower(), item.endpoint))
    return all_peers, found


def describe_scan(peers: list[TailnetPeer], endpoints: list[DiscoveredEndpoint]) -> str:
    """Render discovered tailnet peers and inference endpoints for /tailnet or --tailnet."""
    online = [p for p in peers if p.online and not p.is_self]
    lines = ["Tailnet inference discovery"]
    if not online:
        lines.append("No other online Tailscale machines found.")
    else:
        lines.append("Online peers: " + ", ".join(f"{p.hostname} ({p.os or 'unknown'})" for p in online))

    ready = [e for e in endpoints if e.status == "ready"]
    auth_hits = [e for e in endpoints if e.status == "auth_required"]
    down = [e for e in endpoints if e.status == "backend_down"]

    lines.append("")
    if ready:
        lines.append("Ready inference servers:")
        for item in ready:
            model_list = ", ".join(item.models[:4]) if item.models else "none loaded yet"
            if len(item.models) > 4:
                model_list += f" (+{len(item.models) - 4} more)"
            lines.append(f"  ● {item.peer.hostname}  ·  {item.endpoint}")
            lines.append(f"    Models: {model_list}")
            default_model = f" {item.models[0]}" if item.models else ""
            lines.append(f"    Connect: /connect {item.peer.slug} {item.endpoint}{default_model}")
    elif not auth_hits:
        lines.append("No live inference servers responded right now.")

    if auth_hits:
        if ready:
            lines.append("")
        lines.append("Inference servers requiring a Bearer API key (HTTP 401/403):")
        for item in auth_hits:
            lines.append(f"  ◆ {item.peer.hostname}  ·  {item.endpoint}")
            lines.append(f"    Connect privately: /connect {item.peer.slug} {item.endpoint} - <API_KEY_OR_ENV>")

    if down:
        lines.append("")
        lines.append("Configured Tailscale Serve routes with stopped backend (HTTP 502):")
        for item in down:
            lines.append(f"  ○ {item.peer.hostname}  ·  {item.endpoint}")
            lines.append(f"    Start Strata (or your local server) on {item.peer.hostname}, or add now:")
            lines.append(f"    /tailnet add {item.peer.slug} {item.endpoint}")

    lines.extend([
        "",
        "Commands:",
        "  /tailnet                                   Rescan online tailnet machines",
        "  /tailnet add name url [model] [ENV_KEY]    Save and enable a Strata/OpenAI endpoint",
    ])
    return "\n".join(lines)


def _toml_str(value: str) -> str:
    return json.dumps(value)


def _toml_list(values: tuple[str, ...] | list[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def save_provider(
    config_path: Path,
    key: str,
    endpoint: str,
    *,
    label: str = "",
    model: str = "",
    api_key_env: str = "",
    models: tuple[str, ...] | list[str] | None = None,
    models_dir: str | None = None,
    models_command: tuple[str, ...] | list[str] | None = None,
    switch_command: tuple[str, ...] | list[str] | None = None,
) -> Path:
    """Safely add or update an OpenAI-compatible provider section in providers.toml."""
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", key):
        raise ValueError("Provider name must be lowercase letters/digits/-/_ (1–24 chars).")
    clean_url = validate_endpoint(endpoint)
    clean_label = (label or key.capitalize()).strip()
    clean_model = model.strip()
    clean_env = api_key_env.strip()
    if clean_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean_env):
        raise ValueError("Invalid api_key_env variable name.")

    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    existing_entry: dict = {}
    if existing.strip():
        # Verify existing file is valid TOML before modifying.
        parsed = tomllib.loads(existing)
        existing_entry = (parsed.get("providers") or {}).get(key) or {}
        if not isinstance(existing_entry, dict):
            existing_entry = {}

    eff_models = list(models) if models is not None else list(existing_entry.get("models") or [])
    eff_models_dir = models_dir.strip() if models_dir is not None else str(existing_entry.get("models_dir") or "").strip()
    eff_models_cmd = list(models_command) if models_command is not None else list(existing_entry.get("models_command") or [])
    eff_switch_cmd = list(switch_command) if switch_command is not None else list(existing_entry.get("switch_command") or [])
    if eff_switch_cmd and not any(("{model}" in arg or "{model_path}" in arg) for arg in eff_switch_cmd):
        raise ValueError("switch_command must include {model} or {model_path}.")

    # Remove an existing [providers.<key>] block if present so updates stay clean.
    section_re = re.compile(
        rf"(?ms)^\[providers\.{re.escape(key)}\]\s*\n.*?(?=^\[|\Z)"
    )
    stripped = section_re.sub("", existing).rstrip()

    block_lines = [
        f"[providers.{key}]",
        f"label = {_toml_str(clean_label)}",
        'protocol = "openai"',
        f"endpoint = {_toml_str(clean_url)}",
    ]
    if clean_model:
        block_lines.append(f"model = {_toml_str(clean_model)}")
    if clean_env:
        block_lines.append(f"api_key_env = {_toml_str(clean_env)}")
    if eff_models:
        block_lines.append(f"models = {_toml_list(eff_models)}")
    if eff_models_dir:
        block_lines.append(f"models_dir = {_toml_str(eff_models_dir)}")
    if eff_models_cmd:
        block_lines.append(f"models_command = {_toml_list(eff_models_cmd)}")
    if eff_switch_cmd:
        block_lines.append(f"switch_command = {_toml_list(eff_switch_cmd)}")
    block_lines.append("input_price = 0.0")
    block_lines.append("output_price = 0.0")
    block = "\n".join(block_lines) + "\n"
    updated = (stripped + "\n\n" + block) if stripped else block
    tomllib.loads(updated)
    config_path.write_text(updated, encoding="utf-8")
    return config_path


def remove_provider(config_path: Path, key: str) -> bool:
    """Remove a [providers.<key>] section from providers.toml if present."""
    if not config_path.exists():
        return False
    existing = config_path.read_text(encoding="utf-8")
    section_re = re.compile(rf"(?ms)^\[providers\.{re.escape(key)}\]\s*\n.*?(?=^\[|\Z)")
    updated, removed = section_re.subn("", existing)
    if not removed:
        return False
    cleaned = re.sub(r"\n{3,}", "\n\n", updated).strip()
    if cleaned:
        tomllib.loads(cleaned)
        config_path.write_text(cleaned + "\n", encoding="utf-8")
    else:
        config_path.write_text("", encoding="utf-8")
    return True
