"""Discover and switch local models across OpenAI-compatible servers, folders, and CLIs."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import auth, openai_http

MODEL_FILE_EXTS = (".gguf", ".safetensors", ".mlx", ".bin", ".onnx", ".pt", ".pth")
IGNORED_EXTS = (
    ".part", ".tmp", ".download", ".crdownload", ".aria2",
    ".json", ".txt", ".md", ".yaml", ".yml", ".log", ".sha256", ".toml", ".lock",
)
SHARD_RE = re.compile(r"-\d{5}-of-\d{5}$", re.I)
FORBIDDEN_CHARS_RE = re.compile(r"[;&|$`()<>'\"\r\n\x00]")
MAX_MODEL_ID_LEN = 160
MAX_MODEL_PATH_LEN = 512

_PROVIDER_LOCKS: dict[str, asyncio.Lock] = {}


def _provider_lock(key: str) -> asyncio.Lock:
    lock = _PROVIDER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _PROVIDER_LOCKS[key] = lock
    return lock


@dataclass(frozen=True)
class ModelEntry:
    id: str
    path: str = ""
    source: str = ""
    loaded: bool = False


@dataclass(frozen=True)
class ModelCatalog:
    entries: tuple[ModelEntry, ...] = ()
    loaded: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(e.id for e in self.entries)

    def resolve(self, requested: str) -> ModelEntry | None:
        cleaned = (requested or "").strip()
        if not cleaned:
            return None
        for entry in self.entries:
            if entry.id == cleaned or (entry.path and entry.path == cleaned):
                return entry
        low = cleaned.lower()
        for entry in self.entries:
            if entry.id.lower() == low:
                return entry
        norm = normalize_model_key(cleaned)
        if norm:
            exact_norm = [e for e in self.entries if normalize_model_key(e.id) == norm]
            if len(exact_norm) == 1:
                return exact_norm[0]
        prefix_hits = [e for e in self.entries if e.id.lower().startswith(low)]
        if len(prefix_hits) == 1:
            return prefix_hits[0]
        sub_hits = [e for e in self.entries if low in e.id.lower()]
        if len(sub_hits) == 1:
            return sub_hits[0]
        if norm:
            norm_hits = [e for e in self.entries if norm in normalize_model_key(e.id)]
            if len(norm_hits) == 1:
                return norm_hits[0]
        return None

    def prompt_summary(self) -> dict[str, Any] | list[str]:
        ids = list(self.ids)
        loaded = list(self.loaded)
        if not ids:
            return loaded
        if loaded and set(loaded) != set(ids):
            return {"loaded": loaded, "available": ids}
        return ids


def normalize_model_key(value: str) -> str:
    """Reduce a model ID or filename to a normalized alphanumeric stem for matching."""
    base = re.split(r"[/\\]", (value or "").strip().rstrip("/\\"))[-1]
    low = base.lower()
    for ext in MODEL_FILE_EXTS:
        if low.endswith(ext):
            base = base[: -len(ext)]
            break
    base = SHARD_RE.sub("", base)
    return re.sub(r"[^a-z0-9]+", "", base.lower())


def model_matches(requested: str, candidate: str) -> bool:
    """Return True if requested model refers to candidate (exact, case-insensitive, or stem)."""
    req = (requested or "").strip()
    cand = (candidate or "").strip()
    if not req or not cand:
        return False
    if req == cand or req.lower() == cand.lower():
        return True
    req_norm = normalize_model_key(req)
    cand_norm = normalize_model_key(cand)
    if not req_norm or not cand_norm:
        return False
    return req_norm == cand_norm


def validate_model_id(name: str) -> str:
    """Validate a model ID for API requests and safe command substitution."""
    if not isinstance(name, str):
        raise ValueError("Model name must be a string.")
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Model name must not be empty.")
    if len(cleaned) > MAX_MODEL_ID_LEN:
        raise ValueError(f"Model name exceeds {MAX_MODEL_ID_LEN} characters.")
    if cleaned.startswith("-"):
        raise ValueError("Model name must not start with '-'.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned) or FORBIDDEN_CHARS_RE.search(cleaned):
        raise ValueError("Model name contains unsafe characters.")
    return cleaned


def validate_model_path(path: str) -> str:
    """Validate a model path for safe substitution into switch_command."""
    if not isinstance(path, str):
        raise ValueError("Model path must be a string.")
    cleaned = path.strip()
    if not cleaned:
        raise ValueError("Model path must not be empty.")
    if len(cleaned) > MAX_MODEL_PATH_LEN:
        raise ValueError(f"Model path exceeds {MAX_MODEL_PATH_LEN} characters.")
    if cleaned.startswith("-"):
        raise ValueError("Model path must not start with '-'.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned) or FORBIDDEN_CHARS_RE.search(cleaned):
        raise ValueError("Model path contains unsafe characters.")
    return cleaned


def _join_remote_path(base_dir: str, name: str) -> str:
    if not base_dir:
        return name
    # Keep already-absolute POSIX or Windows paths untouched.
    if name.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", name) or name.startswith("\\\\"):
        return name
    sep = "\\" if ("\\" in base_dir and "/" not in base_dir) else "/"
    return base_dir.rstrip("/\\") + sep + name.lstrip("/\\")


def _derive_model_id(raw_name: str, *, is_dir: bool | None = None) -> tuple[str, int] | None:
    """Extract (model_id, shard_rank) from a filename or folder name, or None to ignore."""
    cleaned = raw_name.strip().rstrip("/\\")
    if not cleaned:
        return None
    base = re.split(r"[/\\]", cleaned)[-1]
    if not base or base.startswith("."):
        return None
    low = base.lower()
    if any(low.endswith(ext) for ext in IGNORED_EXTS):
        return None
    for ext in MODEL_FILE_EXTS:
        if low.endswith(ext):
            stem = base[: -len(ext)]
            shard_match = SHARD_RE.search(stem)
            shard_rank = 1
            if shard_match:
                try:
                    shard_rank = int(shard_match.group(0)[1:6])
                except ValueError:
                    shard_rank = 1
                stem = stem[: shard_match.start()]
            stem = stem.strip(" .-_")
            return (stem, shard_rank) if stem else None
    if is_dir is True:
        return base, 0
    if is_dir is False:
        return None
    # Unknown entry type (e.g. plain `ls -1` line): accept extensionless names or
    # model folder names (like `muse-glimmer-1.5` or `qwen3.5`), skip obvious non-model files.
    if re.search(r"\.(?:py|sh|bat|ps1|exe|dll|so|dylib|zip|tar|gz|bz2|xz|png|jpg|jpeg|pdf|csv|html)$", low):
        return None
    return base, 0


def _merge_candidate(best: dict[str, tuple[int, ModelEntry]], model_id: str, rank: int, entry: ModelEntry) -> None:
    prev = best.get(model_id)
    if prev is None or rank < prev[0]:
        best[model_id] = (rank, entry)


def scan_models_dir(directory: str) -> list[ModelEntry]:
    """Scan a local directory for downloaded model files and model subdirectories."""
    root = Path(os.path.expanduser(directory.strip()))
    if not root.exists() or not root.is_dir():
        raise ValueError(f"Models folder not found: {directory}")
    best: dict[str, tuple[int, ModelEntry]] = {}
    for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith("."):
            continue
        if child.is_file():
            parsed = _derive_model_id(child.name, is_dir=False)
            if parsed:
                model_id, rank = parsed
                _merge_candidate(best, model_id, rank, ModelEntry(model_id, str(child), source="dir"))
        elif child.is_dir():
            # If the folder directly contains model weights, prefer pointing to the first weight
            # file only if it's a single-file wrapper; otherwise use the folder itself (MLX/HF/Strata).
            inner_ggufs = sorted(
                p for p in child.iterdir()
                if p.is_file() and p.name.lower().endswith(".gguf") and not p.name.startswith(".")
            )
            has_config = any((child / name).is_file() for name in ("config.json", "tokenizer.json", "model.safetensors.index.json"))
            if inner_ggufs and not has_config:
                for gguf in inner_ggufs:
                    parsed = _derive_model_id(gguf.name, is_dir=False)
                    if parsed:
                        model_id, rank = parsed
                        _merge_candidate(best, model_id, rank, ModelEntry(model_id, str(gguf), source="dir"))
            else:
                parsed = _derive_model_id(child.name, is_dir=True)
                if parsed:
                    model_id, rank = parsed
                    _merge_candidate(best, model_id, rank, ModelEntry(model_id, str(child), source="dir"))
    return [item[1] for item in best.values()]


def parse_model_listing(output: str, *, base_dir: str = "", source: str = "command") -> list[ModelEntry]:
    """Parse JSON or newline-separated filenames/paths from a models_command."""
    text = (output or "").strip()
    if not text:
        return []
    # Try JSON formats first: ["a", "b"], {"models": [...]}, {"data": [{"id": ...}]}.
    if text[0] in "[{":
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            items: list[Any] = []
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                raw_items = data.get("models") if isinstance(data.get("models"), list) else data.get("data")
                if isinstance(raw_items, list):
                    items = raw_items
            entries: list[ModelEntry] = []
            seen: set[str] = set()
            for item in items:
                if isinstance(item, str) and item.strip():
                    raw = item.strip()
                    parsed = _derive_model_id(raw)
                    model_id = parsed[0] if parsed else raw
                    path = _join_remote_path(base_dir, raw) if base_dir else (raw if ("/" in raw or "\\" in raw) else "")
                elif isinstance(item, dict):
                    raw_id = item.get("id") or item.get("name") or item.get("model") or ""
                    raw_path = item.get("path") or ""
                    if not isinstance(raw_id, str) or not raw_id.strip():
                        continue
                    model_id = raw_id.strip()
                    path = _join_remote_path(base_dir, raw_path.strip()) if isinstance(raw_path, str) and raw_path.strip() else ""
                else:
                    continue
                if model_id not in seen:
                    seen.add(model_id)
                    entries.append(ModelEntry(model_id, path, source=source))
            return entries

    best: dict[str, tuple[int, ModelEntry]] = {}
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        parsed = _derive_model_id(raw)
        if not parsed:
            continue
        model_id, rank = parsed
        full_path = _join_remote_path(base_dir, raw)
        _merge_candidate(best, model_id, rank, ModelEntry(model_id, full_path, source=source))
    return [item[1] for item in best.values()]


def run_models_command(command: tuple[str, ...], *, models_dir: str = "", timeout: float = 10.0) -> list[ModelEntry]:
    """Run a configured models_command without a shell and parse its output."""
    if not command:
        return []
    argv = [models_dir if arg == "{models_dir}" else arg.replace("{models_dir}", models_dir) for arg in command]
    exe = shutil.which(os.path.expanduser(argv[0])) if not Path(argv[0]).is_absolute() else argv[0]
    if not exe or not os.path.isfile(exe):
        raise ValueError(f"models_command executable not found: {argv[0]}")
    argv[0] = exe
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"models_command failed: {exc}") from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout).decode("utf-8", errors="replace").strip()[-240:]
        raise ValueError(f"models_command exited {res.returncode}: {err}".strip())
    stdout = res.stdout.decode("utf-8", errors="replace")
    return parse_model_listing(stdout, base_dir=models_dir, source="command")


def discover_catalog(
    provider,
    *,
    provider_key: str = "",
    api_key: str = "",
    timeout: float = 4.0,
) -> ModelCatalog:
    """Merge live loaded models, folder/command downloaded models, and static config models."""
    errors: list[str] = []
    loaded: list[str] = []
    discovered: list[ModelEntry] = []

    lookup_key = provider_key or getattr(provider, "key", "") or provider.label.lower()
    if provider.endpoint:
        resolved_key = api_key or auth.get_key(lookup_key, api_key_env=provider.api_key_env)
        try:
            loaded = openai_http.list_models(provider.endpoint, api_key=resolved_key, timeout=timeout)
        except Exception as exc:
            errors.append(f"HTTP models query: {exc}")

    models_command = getattr(provider, "models_command", ()) or ()
    models_dir = getattr(provider, "models_dir", "") or ""
    static_models = getattr(provider, "models", ()) or ()

    if models_command:
        try:
            discovered.extend(run_models_command(models_command, models_dir=models_dir, timeout=max(timeout, 6.0)))
        except ValueError as exc:
            errors.append(str(exc))
    elif models_dir:
        try:
            discovered.extend(scan_models_dir(models_dir))
        except ValueError as exc:
            errors.append(str(exc))

    for name in static_models:
        if isinstance(name, str) and name.strip():
            discovered.append(ModelEntry(name.strip(), source="config"))

    merged: list[ModelEntry] = []
    by_norm: dict[str, int] = {}

    def add_entry(entry: ModelEntry) -> None:
        norm = normalize_model_key(entry.id) or entry.id.lower()
        idx = by_norm.get(norm)
        if idx is None:
            by_norm[norm] = len(merged)
            merged.append(entry)
        else:
            existing = merged[idx]
            merged[idx] = ModelEntry(
                id=existing.id,
                path=existing.path or entry.path,
                source=existing.source or entry.source,
                loaded=existing.loaded or entry.loaded,
            )

    for entry in discovered:
        is_loaded = any(model_matches(entry.id, lm) for lm in loaded)
        add_entry(ModelEntry(entry.id, entry.path, entry.source, loaded=is_loaded))

    for lm in loaded:
        add_entry(ModelEntry(lm, source="api", loaded=True))

    return ModelCatalog(entries=tuple(merged), loaded=tuple(loaded), errors=tuple(errors))


def _substitute_switch_argv(command: tuple[str, ...], model_id: str, model_path: str) -> list[str]:
    safe_id = validate_model_id(model_id)
    safe_path = validate_model_path(model_path) if model_path else safe_id
    argv: list[str] = []
    for arg in command:
        replaced = arg.replace("{model_path}", safe_path).replace("{model}", safe_id)
        argv.append(replaced)
    exe = shutil.which(os.path.expanduser(argv[0])) if not Path(argv[0]).is_absolute() else argv[0]
    if not exe or not os.path.isfile(exe):
        raise ValueError(f"switch_command executable not found: {argv[0]}")
    argv[0] = exe
    return argv


async def ensure_model(
    provider,
    requested_model: str,
    *,
    provider_key: str = "",
    api_key: str = "",
    activity: Callable[[str], None] = lambda _: None,
    switch_timeout: float = 120.0,
    ready_timeout: float = 30.0,
    poll_interval: float = 0.5,
    error_cls: type[Exception] = RuntimeError,
) -> str:
    """Resolve and (when switch_command is configured) load requested_model on provider."""
    clean_req = validate_model_id(requested_model)
    lookup_key = provider_key or getattr(provider, "key", "") or provider.label.lower()
    host = urllib.parse.urlsplit(provider.endpoint).netloc if provider.endpoint else provider.label
    switch_command = getattr(provider, "switch_command", ()) or ()

    async with _provider_lock(lookup_key):
        catalog = await asyncio.to_thread(
            discover_catalog, provider, provider_key=lookup_key, api_key=api_key, timeout=5.0
        )
        resolved = catalog.resolve(clean_req)
        target_id = resolved.id if resolved else clean_req
        target_path = resolved.path if resolved else ""

        # If the server already has this model loaded, reuse it with zero switch overhead.
        for live in catalog.loaded:
            if model_matches(target_id, live) or model_matches(clean_req, live):
                return live

        if not switch_command:
            return target_id

        previous_loaded = set(catalog.loaded)
        try:
            argv = _substitute_switch_argv(switch_command, target_id, target_path)
        except ValueError as exc:
            raise error_cls(f"Cannot switch {provider.label} to {target_id}: {exc}") from exc

        activity(f"› Switching model → {target_id} · {host}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            async with asyncio.timeout(switch_timeout):
                stdout_b, stderr_b = await proc.communicate()
        except TimeoutError as exc:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise error_cls(
                f"Switching {provider.label} to {target_id} timed out after {int(switch_timeout)}s."
            ) from exc
        except OSError as exc:
            raise error_cls(f"Failed to run switch_command for {provider.label}: {exc}") from exc

        if proc.returncode != 0:
            detail = (stderr_b or stdout_b).decode("utf-8", errors="replace").strip()[-400:]
            raise error_cls(
                f"Failed to switch {provider.label} to {target_id} (exit {proc.returncode}). {detail}".strip()
            )

        # Poll /v1/models briefly so servers like Strata finish loading weights before inference.
        if provider.endpoint:
            deadline = time.monotonic() + ready_timeout
            resolved_key = api_key or auth.get_key(lookup_key, api_key_env=provider.api_key_env)
            while True:
                try:
                    live_models = await asyncio.to_thread(
                        openai_http.list_models, provider.endpoint, api_key=resolved_key, timeout=4.0
                    )
                except Exception:
                    live_models = []
                for live in live_models:
                    if model_matches(target_id, live) or model_matches(clean_req, live):
                        activity(f"✓ Model ready · {live}")
                        return live
                # Single-model server (e.g. Strata) switched to a model whose API ID differs from filename.
                if len(live_models) == 1 and live_models[0] not in previous_loaded:
                    activity(f"✓ Model ready · {live_models[0]}")
                    return live_models[0]
                if time.monotonic() >= deadline:
                    if live_models and len(live_models) == 1 and live_models[0] not in previous_loaded:
                        return live_models[0]
                    break
                await asyncio.sleep(poll_interval)

        activity(f"✓ Model switched · {target_id}")
        return target_id


def describe_models(
    providers: dict[str, Any],
    catalogs: dict[str, ModelCatalog],
    active_models: dict[str, str] | None = None,
    *,
    only: str = "",
) -> str:
    """Render a readable summary of loaded and downloaded local models for /models."""
    lines = ["Local & remote inference models"]
    keys = [only] if only else [
        k for k, p in providers.items()
        if p.protocol == "openai" or getattr(p, "models", ()) or getattr(p, "models_dir", "") or getattr(p, "models_command", ())
    ]
    if not keys:
        lines.append("")
        lines.append("No OpenAI-compatible or local model providers connected.")
        lines.append("Connect one first with: /connect nalle http://<host>:47832/v1")
        return "\n".join(lines)

    for key in keys:
        prov = providers.get(key)
        if prov is None:
            continue
        cat = catalogs.get(key, ModelCatalog())
        lines.append("")
        pinned = prov.model or "auto (orchestrator chooses)"
        active = (active_models or {}).get(key, "")
        header = f"◆ @{key} ({prov.label})"
        if prov.endpoint:
            header += f"  ·  {prov.endpoint}"
        lines.append(header)
        lines.append(f"  Default: {pinned}" + (f"  ·  Last active: {active}" if active and active != prov.model else ""))
        if getattr(prov, "models_dir", ""):
            lines.append(f"  Folder:  {prov.models_dir}")
        if getattr(prov, "models_command", ()):
            lines.append(f"  Scan:    {shlex.join(prov.models_command)}")
        if getattr(prov, "switch_command", ()):
            lines.append(f"  Switch:  {shlex.join(prov.switch_command)}")

        if cat.entries:
            lines.append("  Models:")
            for entry in cat.entries:
                marker = "●" if entry.loaded else "○"
                tag = "loaded" if entry.loaded else (entry.source or "available")
                suffix = f"  [{tag}]"
                lines.append(f"    {marker} {entry.id}{suffix}")
        elif cat.loaded:
            lines.append("  Loaded: " + ", ".join(cat.loaded))
        else:
            lines.append("  Models: none discovered yet")
        for err in cat.errors:
            lines.append(f"  Note: {err}")

    lines.extend([
        "",
        "Commands:",
        "  /models [provider]                                   Refresh & list models",
        "  /model provider model|auto                           Switch or pin model (auto = orchestrator decides)",
        "  /models folder provider /path/to/models [ssh_host]   Glance at a local or SSH models folder",
        "  /models switch provider cmd ... {model_path}         Set command to load a model (e.g. Strata)",
    ])
    return "\n".join(lines)
