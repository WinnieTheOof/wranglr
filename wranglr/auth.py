"""Private, 0600-permissioned local API key store outside any project repository."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def default_auth_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "wranglr/auth.json"


def _load_all(path: Path) -> dict[str, dict[str, str]]:
    try:
        if not path.exists() or not path.is_file() or path.is_symlink():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    cleaned: dict[str, dict[str, str]] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("api_key"), str):
            cleaned[k] = {"api_key": v["api_key"]}
    return cleaned


def _write_all(path: Path, data: dict[str, dict[str, str]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".auth-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def get_key(provider_key: str, *, api_key_env: str = "", auth_path: Path | None = None) -> str:
    """Resolve a provider's API key from env var first, then private local auth.json."""
    if api_key_env:
        env_val = os.environ.get(api_key_env, "").strip()
        if env_val:
            return env_val
    path = auth_path or default_auth_path()
    entry = _load_all(path).get(provider_key)
    return entry["api_key"].strip() if entry else ""


def has_key(provider_key: str, *, api_key_env: str = "", auth_path: Path | None = None) -> bool:
    return bool(get_key(provider_key, api_key_env=api_key_env, auth_path=auth_path))


def set_key(provider_key: str, api_key: str, *, auth_path: Path | None = None) -> Path:
    """Save an API key in 0600 local auth.json without touching providers.toml or any repo."""
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("API key must not be empty.")
    path = auth_path or default_auth_path()
    data = _load_all(path)
    data[provider_key] = {"api_key": cleaned}
    _write_all(path, data)
    return path


def delete_key(provider_key: str, *, auth_path: Path | None = None) -> bool:
    path = auth_path or default_auth_path()
    data = _load_all(path)
    if provider_key not in data:
        return False
    del data[provider_key]
    _write_all(path, data)
    return True
