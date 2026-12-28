"""Persistent project specialists (domain orchestrators)."""

from __future__ import annotations

import copy
import re
from typing import Any

MAX_SPECIALISTS = 8
MAX_ROLE_LEN = 120
SPECIALIST_ID_RE = re.compile(r"[a-z][a-z0-9_-]{0,23}")

_HIRE_KEYS = frozenset({"name", "provider", "role"})
_TEAM_ENTRY_KEYS = frozenset({"provider", "role"})
_PROVIDER_LIST_KEYS = ("providers", "allowed_providers", "allow_providers", "delegate_providers")
_SPECIAL_PERM_KEYS = frozenset(
    {
        "cross_provider",
        "allow_cross_provider",
        "provider",
        "slots",
        *_PROVIDER_LIST_KEYS,
    }
)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _validate_name(name: Any) -> str:
    if not isinstance(name, str) or SPECIALIST_ID_RE.fullmatch(name) is None:
        raise ValueError(f"invalid specialist id: {name!r}")
    return name


def _validate_role(role: Any) -> str:
    if not isinstance(role, str) or _has_control_chars(role):
        raise ValueError("specialist role must be a single-line string")
    cleaned = role.strip()
    if not cleaned:
        raise ValueError("specialist role must not be empty")
    if len(cleaned) > MAX_ROLE_LEN:
        raise ValueError(f"specialist role exceeds {MAX_ROLE_LEN} characters")
    return cleaned


def _validate_provider_name(provider: Any) -> str:
    if (
        not isinstance(provider, str)
        or not provider.strip()
        or provider != provider.strip()
        or _has_control_chars(provider)
    ):
        raise ValueError(f"invalid provider: {provider!r}")
    return provider


def _require_available(provider: Any, available: Any) -> str:
    if not isinstance(available, dict):
        raise ValueError("available providers must be a dict")
    valid_provider = _validate_provider_name(provider)
    if valid_provider not in available:
        raise ValueError(f"provider {valid_provider!r} is not available")
    info = available[valid_provider]
    if isinstance(info, bool):
        enabled = info
    elif isinstance(info, int):
        enabled = info > 0
    elif isinstance(info, dict):
        if "enabled" in info and not info["enabled"]:
            enabled = False
        elif "disabled" in info and info["disabled"]:
            enabled = False
        elif "slots" in info:
            enabled = _is_positive_int(info["slots"])
        else:
            enabled = True
    else:
        enabled = bool(info)
    if not enabled:
        raise ValueError(f"provider {valid_provider!r} is disabled")
    return valid_provider


def _validate_slots(slots: Any) -> None:
    if not isinstance(slots, dict):
        raise ValueError("slots must be a dict")
    for provider, count in slots.items():
        _validate_provider_name(provider)
        if not _is_non_negative_int(count):
            raise ValueError(f"invalid slot count for provider {provider!r}")


def _require_slot_enabled(provider: Any, slots: dict[str, int]) -> str:
    valid_provider = _validate_provider_name(provider)
    if not _is_positive_int(slots.get(valid_provider)):
        raise ValueError(f"provider {valid_provider!r} is disabled")
    return valid_provider


def _validate_team(team: Any) -> dict[str, dict[str, str]]:
    if not isinstance(team, dict):
        raise ValueError("team must be a dict")
    if len(team) > MAX_SPECIALISTS:
        raise ValueError(f"team exceeds maximum of {MAX_SPECIALISTS} specialists")
    validated: dict[str, dict[str, str]] = {}
    for name, entry in team.items():
        valid_name = _validate_name(name)
        if not isinstance(entry, dict) or set(entry.keys()) != _TEAM_ENTRY_KEYS:
            raise ValueError(f"invalid team entry for specialist {valid_name!r}")
        validated[valid_name] = {
            "provider": _validate_provider_name(entry["provider"]),
            "role": _validate_role(entry["role"]),
        }
    return validated


def _get_project_team(project: Any, *, init_if_none: bool = False) -> dict[str, dict[str, str]]:
    if not hasattr(project, "team"):
        raise ValueError("project must define a team attribute")
    team = project.team
    if team is None:
        if init_if_none:
            team = {}
            project.team = team
            return team
        return {}
    if not isinstance(team, dict):
        raise ValueError("project.team must be a dict")
    return team


def _check_provider_list(values: Any, expected_provider: str) -> None:
    if not isinstance(values, (list, tuple, set)) or not values:
        raise ValueError("cross-provider permissions are not allowed")
    for item in values:
        if not isinstance(item, str) or item != expected_provider:
            raise ValueError("cross-provider permissions are not allowed")


def _check_task_slots(task_slots: Any, expected_provider: str) -> None:
    if not isinstance(task_slots, dict):
        raise ValueError("invalid task slots")
    for provider, count in task_slots.items():
        if provider != expected_provider:
            raise ValueError("cross-provider permissions are not allowed")
        if not _is_positive_int(count):
            raise ValueError("invalid task slot count")


def _check_permissions_value(perms: Any, expected_provider: str) -> None:
    if perms is None:
        return
    if isinstance(perms, bool):
        if perms:
            raise ValueError("cross-provider permissions are not allowed")
        return
    if isinstance(perms, str):
        if perms != expected_provider:
            raise ValueError("cross-provider permissions are not allowed")
        return
    if isinstance(perms, (list, tuple, set)):
        for item in perms:
            if not isinstance(item, str) or item != expected_provider:
                raise ValueError("cross-provider permissions are not allowed")
        return
    if isinstance(perms, dict):
        if perms.get("cross_provider") or perms.get("allow_cross_provider"):
            raise ValueError("cross-provider permissions are not allowed")
        if "provider" in perms and perms["provider"] != expected_provider:
            raise ValueError("cross-provider permissions are not allowed")
        for key in _PROVIDER_LIST_KEYS:
            if key in perms:
                _check_provider_list(perms[key], expected_provider)
        if "slots" in perms:
            _check_task_slots(perms["slots"], expected_provider)
        for key, value in perms.items():
            if key in _SPECIAL_PERM_KEYS:
                continue
            if key != expected_provider and value:
                raise ValueError("cross-provider permissions are not allowed")
        return
    raise ValueError("invalid permissions value")


def _check_specialist_permissions(raw_task: dict[str, Any], expected_provider: str) -> None:
    if raw_task.get("cross_provider") or raw_task.get("allow_cross_provider"):
        raise ValueError("cross-provider permissions are not allowed")
    for key in _PROVIDER_LIST_KEYS:
        if key in raw_task:
            _check_provider_list(raw_task[key], expected_provider)
    if "slots" in raw_task:
        _check_task_slots(raw_task["slots"], expected_provider)
    if "permissions" in raw_task:
        _check_permissions_value(raw_task["permissions"], expected_provider)


def _format_specialist_task(task_text: str, role: str) -> str:
    body = task_text.strip()
    sep = " " if body[-1] in ".!?" else ". "
    suffix = role if role[-1] in ".!?" else f"{role}."
    return f"{body}{sep}Role: {suffix}"


def hire(project: Any, name: str, provider: str, role: str, available: dict[str, Any]) -> None:
    """Hire a persistent domain specialist onto project.team."""
    team = _get_project_team(project, init_if_none=True)
    valid_name = _validate_name(name)
    if valid_name in team:
        raise ValueError(f"specialist {valid_name!r} is already hired")
    if len(team) >= MAX_SPECIALISTS:
        raise ValueError(f"cannot hire more than {MAX_SPECIALISTS} specialists")
    valid_provider = _require_available(provider, available)
    valid_role = _validate_role(role)
    team[valid_name] = {"provider": valid_provider, "role": valid_role}


def fire(project: Any, name: str) -> None:
    """Remove an existing specialist from project.team."""
    team = _get_project_team(project)
    valid_name = _validate_name(name)
    if valid_name not in team:
        raise ValueError(f"unknown specialist: {valid_name!r}")
    del team[valid_name]


def describe(project: Any) -> str:
    """Return a human-readable report of the project's hired specialists."""
    local_team = _validate_team(_get_project_team(project))
    repo_team: dict[str, dict[str, str]] = {}
    project_path = getattr(project, "path", None)
    if project_path is not None:
        from . import repo_config

        repo_team = repo_config.load(project_path).team
    merged = {name: dict(entry) for name, entry in repo_team.items()}
    for name, entry in local_team.items():
        if name in merged or len(merged) < MAX_SPECIALISTS:
            merged[name] = dict(entry)
    if not merged:
        return f"No specialists hired (0/{MAX_SPECIALISTS})."
    lines = [f"Specialists ({len(merged)}/{MAX_SPECIALISTS}):"]
    for name in sorted(merged):
        entry = merged[name]
        source = " (repo)" if name in repo_team and name not in local_team else ""
        lines.append(f"  {name} [{entry['provider']}]{source}: {entry['role']}")
    return "\n".join(lines)


def prepare(
    plan: dict[str, Any],
    team: dict[str, dict[str, str]],
    slots: dict[str, int],
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    """Validate and normalize specialist hires and task shorthands without mutating inputs."""
    if not isinstance(plan, dict):
        raise ValueError("plan must be a dict")
    _validate_slots(slots)
    updated_team = _validate_team(team)

    if plan.get("cross_provider") or plan.get("allow_cross_provider"):
        raise ValueError("cross-provider permissions are not allowed")

    if "hire" in plan:
        raw_hires = plan["hire"]
        if not isinstance(raw_hires, list):
            raise ValueError("plan['hire'] must be a list")
        for item in raw_hires:
            if not isinstance(item, dict) or set(item.keys()) != _HIRE_KEYS:
                raise ValueError("hire entry must have exactly 'name', 'provider', and 'role'")
            name = _validate_name(item["name"])
            if name in updated_team:
                raise ValueError(f"specialist {name!r} is already hired")
            if len(updated_team) >= MAX_SPECIALISTS:
                raise ValueError(f"cannot hire more than {MAX_SPECIALISTS} specialists")
            provider = _require_slot_enabled(item["provider"], slots)
            role = _validate_role(item["role"])
            updated_team[name] = {"provider": provider, "role": role}

    if "permissions" in plan and plan["permissions"] is not None:
        plan_perms = plan["permissions"]
        if isinstance(plan_perms, bool):
            if plan_perms:
                raise ValueError("cross-provider permissions are not allowed")
        elif isinstance(plan_perms, dict):
            if plan_perms.get("cross_provider") or plan_perms.get("allow_cross_provider"):
                raise ValueError("cross-provider permissions are not allowed")
            for key, value in plan_perms.items():
                if key in updated_team:
                    _check_permissions_value(value, updated_team[key]["provider"])
        else:
            raise ValueError("invalid plan permissions")

    normalized_plan: dict[str, Any] = {
        key: copy.deepcopy(value)
        for key, value in plan.items()
        if key not in {"hire", "tasks"}
    }

    if "tasks" in plan:
        raw_tasks = plan["tasks"]
        if not isinstance(raw_tasks, list):
            raise ValueError("plan['tasks'] must be a list")
        normalized_tasks: list[dict[str, Any]] = []
        seen_specialists: set[str] = set()

        for raw_task in raw_tasks:
            if not isinstance(raw_task, dict):
                raise ValueError("each task must be a dict")
            if "specialist" not in raw_task:
                normalized_tasks.append(copy.deepcopy(raw_task))
                continue

            specialist = _validate_name(raw_task["specialist"])
            if specialist not in updated_team:
                raise ValueError(f"unknown specialist: {specialist!r}")
            if specialist in seen_specialists:
                raise ValueError(f"duplicate specialist in batch: {specialist!r}")
            seen_specialists.add(specialist)

            spec = updated_team[specialist]
            spec_provider = _require_slot_enabled(spec["provider"], slots)
            spec_role = spec["role"]

            if "provider" in raw_task and raw_task["provider"] != spec_provider:
                raise ValueError(
                    f"inconsistent provider for specialist {specialist!r}: "
                    f"expected {spec_provider!r}, got {raw_task['provider']!r}"
                )
            if "role" in raw_task and raw_task["role"] != "lead":
                raise ValueError(
                    f"inconsistent role for specialist {specialist!r}: "
                    f"expected 'lead', got {raw_task['role']!r}"
                )
            _check_specialist_permissions(raw_task, spec_provider)

            raw_task_text = raw_task.get("task")
            if not isinstance(raw_task_text, str) or not raw_task_text.strip():
                raise ValueError(f"specialist {specialist!r} task must be a non-empty string")

            if "title" in raw_task:
                raw_title = raw_task["title"]
                if not isinstance(raw_title, str) or not raw_title.strip():
                    raise ValueError("task title must be a non-empty string")
                title = raw_title.strip()
            else:
                title = specialist

            normalized_task: dict[str, Any] = {
                "specialist": specialist,
                "title": title,
                "role": "lead",
                "provider": spec_provider,
                "task": _format_specialist_task(raw_task_text, spec_role),
            }
            for key, value in raw_task.items():
                if key not in normalized_task:
                    normalized_task[key] = copy.deepcopy(value)
            normalized_tasks.append(normalized_task)

        normalized_plan["tasks"] = normalized_tasks

    return normalized_plan, updated_team
