"""Bounded views of durable project records. No extra model calls or tool transcripts."""

from datetime import datetime
from heapq import nlargest

from . import repo_config
from .state import Project, Turn

MAX_LOG = 32000
MAX_PINS = 12


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _line(text: str, limit: int) -> str:
    line = " ".join(_short(text, limit).split())
    return "".join(ch for ch in line if ch.isprintable())


def context(project: Project, turn: Turn | None = None) -> dict:
    """Pinned facts and the latest milestones survive a chat-context restart."""
    data = {}
    notes = repo_config.effective_memory(project)
    if notes:
        data["memory"] = [_short(note, 256) for note in notes[-MAX_PINS:]]
    # Concurrent requests can finish out of order.
    finished = (t for t in reversed(project.turns)
                if t.ended and t.status in ("done", "partial") and t is not turn
                and not (turn and turn.id is not None and t.id == turn.id))
    milestones = nlargest(3, finished, key=lambda t: t.ended)
    if milestones:
        data["milestones"] = [dict(id=t.id, status=t.status, task=_line(t.request, 120),
                                   result=_line(t.reply, 280)) for t in reversed(milestones)]
    return data


def memory(project: Project) -> str:
    cfg = repo_config.load(project.path)
    lines: list[str] = []
    if cfg.memory:
        lines.append("Repository notes (.wranglr.toml)")
        lines.extend(f"  • {_line(note, 512)}" for note in cfg.memory)
        lines.append("")
    elif cfg.error:
        lines.append(cfg.error)
        lines.append("")
    lines.append("Pinned notes")
    lines.extend(f"{i}. {_line(note, 512)}" for i, note in enumerate(project.memory, 1))
    if not project.memory:
        lines.append("Use /remember to pin a decision or preference.")
    total_notes = len(repo_config.effective_memory(project))
    if total_notes > MAX_PINS:
        lines.append(f"The latest {MAX_PINS} notes go to the lead.")
    lines.extend(["", "Recent milestones"])
    milestones = context(project).get("milestones", [])
    for row in milestones:
        lines.append(f"#{row['id']}  {row['status']}  ·  {row['task']}\n    {row['result']}")
    if not milestones:
        lines.append("Completed work will appear here automatically.")
    return "\n".join(lines)


def recovery(turn: Turn) -> dict:
    """Snapshot outcomes for an explicit recovery, without inheriting approvals."""
    data = dict(id=turn.id, request=_short(turn.request, 2400), status=turn.status,
                reply=_short(turn.reply, 600), completed=[], failed=[], pending=[],
                steering=[_short(text, 400) for text in turn.steering[-6:]],
                clarifications=[{key: _short(msg.get(key, ""), 400) for key in ("question", "answer")}
                                for msg in turn.clarifications[-4:]],
                question=_short(turn.question, 500), review_report=_short(turn.review_report, 600))
    # The engine allows six assignments per turn. Side conversations and raw
    # tool events never enter a new provider's prompt.
    for job in turn.assignments[:6]:
        item = dict(title=_line(job.title, 80), provider=_line(job.provider, 24), role=job.role,
                    status=job.status, task=_short(job.task, 360), report=_short(job.result, 600))
        if job.worktree:
            item["worktree"] = _short(job.worktree, 1024)
        if job.specialist:
            item["specialist"] = _line(job.specialist, 64)
        key = {"done": "completed", "failed": "failed"}.get(job.status, "pending")
        data[key].append(item)
    return data


def _entry(turn: Turn) -> str:
    stamp = datetime.fromtimestamp(turn.started).strftime("%Y-%m-%d %H:%M")
    status = "interrupted" if turn.interrupted else turn.status
    lines = [f"#{turn.id}  {stamp}  ·  @{turn.lead}  ·  {status}", _line(turn.request, 500)]
    if turn.recovery.get("id"):
        lines.append(f"  Recovery of #{turn.recovery['id']}")
    for note in turn.steering[-6:]:
        lines.append("  Steering  ·  " + _line(note, 240))
    for pair in turn.clarifications[-4:]:
        lines.append("  Asked  ·  " + _line(pair.get("question", ""), 200))
        lines.append("  Answer  ·  " + _line(pair.get("answer", ""), 300))
    if turn.question:
        lines.append("  Open question  ·  " + _line(turn.question, 300))
    for job in turn.assignments[:6]:
        label = job.specialist or job.worker_name
        name = f"@{job.provider}/{label}" if label else f"@{job.provider}"
        lines.append(f"  {job.status}  ·  {name}  ·  {_line(job.title, 80)}")
        if job.result:
            lines.append("    " + _line(job.result, 400))
        if job.worktree:
            lines.append("    Checkout  ·  " + _line(job.worktree, 1024))
    if turn.reply:
        lines.append("  Result  ·  " + _line(turn.reply, 720))
    if turn.review_report:
        lines.append("  Review  ·  " + _line(turn.review_report, 500))
    if turn.status in ("failed", "partial", "stopped"):
        lines.append(f"  Inspect partial changes before /recover #{turn.id}.")
    return "\n".join(lines)


def devlog(project: Project) -> str:
    """Show recent complete entries in launch order, even when jobs overlap."""
    pending = [_line(t.text, 160) for t in project.todos if not t.done][:12]
    tail = "Next steps\n" + "\n".join("  • " + text for text in pending) if pending else ""
    remaining = MAX_LOG - len(tail) - 80
    entries = []
    for turn in reversed(project.turns):
        text = _entry(turn)
        if len(text) + 2 > remaining:
            entries.append("Earlier entries omitted.")
            break
        entries.append(text)
        remaining -= len(text) + 2
    if not entries:
        entries.append("Project work will appear here automatically.")
    return "\n\n".join([*reversed(entries), tail]).rstrip()
