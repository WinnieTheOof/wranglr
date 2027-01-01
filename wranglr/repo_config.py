"""Optional read-only per-repository configuration from .wranglr.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import specialists
from .state import PERMISSION_MODES, Project

CONFIG_NAME = ".wranglr.toml"
MAX_BYTES = 32 * 1024
MAX_REPO_MEMORY = 16
MAX_NOTE_LEN = 500


@dataclass(frozen=True)
class RepoConfig:
    path: Path | None = None
    memory: tuple[str, ...] = ()
    team: dict[str, dict[str, str]] = field(default_factory=dict)
    review: bool | None = None
    permissions: str | None = None
    error: str = ""


def _clean_note(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("memory entries must be strings")
    cleaned = " ".join(value.split())
    cleaned = "".join(ch for ch in cleaned if ch.isprintable())
    if not cleaned:
        raise ValueError("memory entries must not be empty")
    if len(cleaned) > MAX_NOTE_LEN:
        raise ValueError(f"memory entries must be at most {MAX_NOTE_LEN} characters")
    return cleaned


def load(project_path: Path) -> RepoConfig:
    """Safely load and validate .wranglr.toml if present in project_path."""
    cfg_path = project_path / CONFIG_NAME
    try:
        if not cfg_path.exists() or not cfg_path.is_file() or cfg_path.is_symlink():
            return RepoConfig()
        resolved_root = project_path.resolve()
        resolved_cfg = cfg_path.resolve()
        if not resolved_cfg.is_relative_to(resolved_root):
            return RepoConfig()
        raw_bytes = resolved_cfg.read_bytes()
        if len(raw_bytes) > MAX_BYTES:
            return RepoConfig(path=cfg_path, error=f"{CONFIG_NAME} exceeds {MAX_BYTES // 1024} KiB limit.")
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        return RepoConfig(path=cfg_path, error=f"Invalid {CONFIG_NAME}: {exc}")

    if not isinstance(data, dict):
        return RepoConfig(path=cfg_path, error=f"Invalid {CONFIG_NAME}: expected a TOML table.")

    try:
        review = None
        if "review" in data:
            if not isinstance(data["review"], bool):
                raise ValueError("'review' must be true or false")
            review = data["review"]

        permissions = None
        if "permissions" in data:
            raw_perm = data["permissions"]
            if not isinstance(raw_perm, str) or raw_perm.strip().lower() not in PERMISSION_MODES:
                raise ValueError("'permissions' must be 'ask', 'workspace', or 'auto'")
            permissions = raw_perm.strip().lower()

        notes: list[str] = []
        if "memory" in data:
            raw_mem = data["memory"]
            if not isinstance(raw_mem, list):
                raise ValueError("'memory' must be an array of strings")
            for item in raw_mem[:MAX_REPO_MEMORY]:
                note = _clean_note(item)
                if note not in notes:
                    notes.append(note)

        team: dict[str, dict[str, str]] = {}
        if "team" in data:
            raw_team = data["team"]
            if not isinstance(raw_team, dict):
                raise ValueError("'team' must be a table of [team.<name>] sections")
            team = specialists._validate_team(raw_team)

        return RepoConfig(path=cfg_path, memory=tuple(notes), team=team, review=review, permissions=permissions)
    except ValueError as exc:
        return RepoConfig(path=cfg_path, error=f"Invalid {CONFIG_NAME}: {exc}")


def effective_memory(project: Project) -> list[str]:
    """Combine checked-in repo memory notes with local project pins (deduplicated)."""
    cfg = load(project.path)
    merged: list[str] = list(cfg.memory)
    for note in project.memory:
        if note not in merged:
            merged.append(note)
    return merged


def effective_team(project: Project) -> dict[str, dict[str, str]]:
    """Combine checked-in repo specialists with local project hires (local overrides)."""
    cfg = load(project.path)
    merged = {name: dict(entry) for name, entry in cfg.team.items()}
    for name, entry in project.team.items():
        if name in merged or len(merged) < specialists.MAX_SPECIALISTS:
            merged[name] = dict(entry)
    return merged


def effective_review(project: Project) -> bool:
    """Return whether independent review is active for this project."""
    if project.review is not None:
        return bool(project.review)
    cfg = load(project.path)
    return bool(cfg.review)


def effective_permissions(project: Project) -> str:
    """Return active tool permission policy ('ask', 'workspace', or 'auto')."""
    if project.permissions in PERMISSION_MODES:
        return project.permissions
    cfg = load(project.path)
    if cfg.permissions in PERMISSION_MODES:
        return cfg.permissions
    return "ask"


def describe(project: Project, providers: dict[str, Any] | None = None) -> str:
    """Render a concise summary of active repository and provider configuration."""
    cfg = load(project.path)
    lines = [f"Project · {project.name} ({project.path})"]
    if cfg.error:
        lines.append(f"Config error: {cfg.error}")
    elif cfg.path is None:
        lines.append(f"No {CONFIG_NAME} in this project.")
    else:
        lines.append(f"Loaded {CONFIG_NAME}:")
        lines.append(f"  Default review: {'on' if cfg.review else 'off' if cfg.review is False else 'unset'}")
        lines.append(f"  Default permissions: {cfg.permissions or 'unset'}")
        lines.append(f"  Repo memory notes: {len(cfg.memory)}")
        for note in cfg.memory:
            lines.append(f"    • {note}")
        lines.append(f"  Repo specialists: {len(cfg.team)}")
        for name in sorted(cfg.team):
            entry = cfg.team[name]
            lines.append(f"    • {name} [{entry['provider']}]: {entry['role']}")

    lines.extend([
        "",
        "Project settings:",
        f"  Lead: @{project.lead}",
        f"  Sessions: {project.session_mode}",
        f"  Handoffs: {project.handoff}",
        f"  Isolate workers: {'on' if project.isolate else 'off'}",
        f"  Independent review: {'on' if effective_review(project) else 'off'}",
        f"  Tool permissions: {effective_permissions(project)}",
    ])
    if providers:
        lines.extend(["", "Providers:"])
        for key, prov in providers.items():
            state = prov.endpoint if prov.endpoint else ("installed" if prov.command else "unavailable")
            auth_note = ""
            if prov.protocol == "openai":
                from . import auth
                if prov.api_key_env:
                    auth_note = f" · env:{prov.api_key_env}"
                elif auth.has_key(key):
                    auth_note = " · key saved"
            model = f" · {prov.model}" if prov.model else ""
            rates = []
            if prov.input_price is not None:
                rates.append(f"${prov.input_price:g}/M in")
            if prov.output_price is not None:
                rates.append(f"${prov.output_price:g}/M out")
            rate_str = f" · {', '.join(rates)}" if rates else ""
            lines.append(f"  @{key} ({prov.label}) [{prov.protocol}] · {state}{model}{auth_note}{rate_str}")
            if getattr(prov, "models", ()):
                lines.append(f"    models: {', '.join(prov.models)}")
            if getattr(prov, "models_dir", ""):
                lines.append(f"    models_dir: {prov.models_dir}")
            if getattr(prov, "models_command", ()):
                lines.append(f"    models_command: {' '.join(prov.models_command)}")
            if getattr(prov, "switch_command", ()):
                lines.append(f"    switch_command: {' '.join(prov.switch_command)}")
    return "\n".join(lines)
